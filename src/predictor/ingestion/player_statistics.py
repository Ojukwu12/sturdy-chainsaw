"""Validated, append-only importer for per-player basketball game statistics."""

from __future__ import annotations

import csv
import math
from datetime import datetime
from typing import TextIO

from ..db import Database

_STAT_COLUMNS = {
    "numMinutes": ("num_minutes", "real"),
    "points": ("points", "int"),
    "assists": ("assists", "int"),
    "blocks": ("blocks", "int"),
    "steals": ("steals", "int"),
    "fieldGoalsAttempted": ("field_goals_attempted", "int"),
    "fieldGoalsMade": ("field_goals_made", "int"),
    "fieldGoalsPercentage": ("field_goals_pct", "real"),
    "threePointersAttempted": ("threes_attempted", "int"),
    "threePointersMade": ("threes_made", "int"),
    "threePointersPercentage": ("threes_pct", "real"),
    "freeThrowsAttempted": ("free_throws_attempted", "int"),
    "freeThrowsMade": ("free_throws_made", "int"),
    "freeThrowsPercentage": ("free_throws_pct", "real"),
    "reboundsDefensive": ("rebounds_defensive", "int"),
    "reboundsOffensive": ("rebounds_offensive", "int"),
    "reboundsTotal": ("rebounds_total", "int"),
    "foulsPersonal": ("fouls_personal", "int"),
    "turnovers": ("turnovers", "int"),
    "plusMinusPoints": ("plus_minus_points", "int"),
}
_PERCENT_COLUMNS = {
    "fieldGoalsPercentage",
    "threePointersPercentage",
    "freeThrowsPercentage",
}
_REQUIRED_COLUMNS = {
    "personId",
    "gameId",
    "playerteamId",
    "opponentteamId",
    "gameDateTimeEst",
    "gameType",
    *_STAT_COLUMNS,
}
_INSERT_COLUMNS = (
    "league_code",
    "person_id",
    "player_name",
    "game_id",
    "player_team_id",
    "opponent_team_id",
    "game_datetime_est",
    "game_type",
    *(_STAT_COLUMNS[column][0] for column in _STAT_COLUMNS),
)


def _parse_stat_value(raw: str | None, *, kind: str, column: str, line_number: int) -> int | float | None:
    value = (raw or "").strip()
    if not value:
        return None
    try:
        parsed = float(value)
    except ValueError as exc:
        raise ValueError(f"CSV line {line_number}: {column} must be numeric, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"CSV line {line_number}: {column} must be finite, got {value!r}")
    if kind == "int":
        if not parsed.is_integer():
            raise ValueError(f"CSV line {line_number}: {column} must be an integer, got {value!r}")
        return int(parsed)
    return parsed


def ingest_player_statistics_csv(
    db: Database,
    *,
    league_code: str,
    csv_file: TextIO,
    batch_size: int = 2000,
) -> dict[str, int]:
    """Validate and stream player-game rows into the append-only staging table.

    The source's EST-labeled timestamp is stored verbatim. When available, the
    source player name is retained for exact provider-name resolution.
    """
    if batch_size < 1:
        raise ValueError("batch_size must be greater than zero")

    league = db.fetchone(
        "SELECT sport_family FROM league_registry WHERE league_code = ?",
        (league_code,),
    )
    if league is None:
        raise ValueError(f"Unknown league_code: {league_code}")
    if league["sport_family"] != "basketball":
        raise ValueError(f"Player statistics can only be imported for basketball leagues: {league_code}")

    reader = csv.DictReader(csv_file)
    headers = reader.fieldnames or []
    if len(headers) != len(set(headers)):
        raise ValueError("CSV contains duplicate column names")
    missing = sorted(_REQUIRED_COLUMNS.difference(headers))
    if missing:
        raise ValueError(f"CSV is missing required columns: {', '.join(missing)}")

    insert_sql = f"""
        INSERT INTO player_game_statistics ({', '.join(_INSERT_COLUMNS)})
        VALUES ({', '.join('?' for _ in _INSERT_COLUMNS)})
        ON CONFLICT (league_code, person_id, game_id) DO NOTHING
    """
    batch: list[tuple[str | int | float | None, ...]] = []
    rows_read = 0
    inserted = 0

    with db.connect() as conn:
        for line_number, row in enumerate(reader, start=2):
            rows_read += 1
            if None in row:
                raise ValueError(f"CSV line {line_number}: row has more values than the header")

            identifiers = {
                "personId": (row.get("personId") or "").strip(),
                "gameId": (row.get("gameId") or "").strip(),
                "playerteamId": (row.get("playerteamId") or "").strip(),
                "opponentteamId": (row.get("opponentteamId") or "").strip(),
                "gameDateTimeEst": (row.get("gameDateTimeEst") or "").strip(),
                "gameType": (row.get("gameType") or "").strip(),
            }
            player_name = (row.get("playerName") or "").strip()
            if not player_name:
                player_name = " ".join(
                    part
                    for part in (
                        (row.get("firstName") or "").strip(),
                        (row.get("lastName") or "").strip(),
                    )
                    if part
                )
            if player_name and len(player_name) > 160:
                raise ValueError(f"CSV line {line_number}: player name is too long")
            for column, value in identifiers.items():
                if not value:
                    raise ValueError(f"CSV line {line_number}: {column} is required")
            try:
                datetime.fromisoformat(identifiers["gameDateTimeEst"])
            except ValueError as exc:
                raise ValueError(
                    f"CSV line {line_number}: gameDateTimeEst is not a valid ISO datetime"
                ) from exc

            stats: list[int | float | None] = []
            for column, column_config in _STAT_COLUMNS.items():
                value = _parse_stat_value(
                    row.get(column),
                    kind=column_config[1],
                    column=column,
                    line_number=line_number,
                )
                if value is not None and column != "plusMinusPoints" and value < 0:
                    raise ValueError(f"CSV line {line_number}: {column} cannot be negative")
                if value is not None and column in _PERCENT_COLUMNS and value > 1:
                    raise ValueError(f"CSV line {line_number}: {column} must be between 0 and 1")
                stats.append(value)
            batch.append(
                (
                    league_code,
                    identifiers["personId"],
                    player_name or None,
                    identifiers["gameId"],
                    identifiers["playerteamId"],
                    identifiers["opponentteamId"],
                    identifiers["gameDateTimeEst"],
                    identifiers["gameType"],
                    *stats,
                )
            )

            if len(batch) >= batch_size:
                cursor = db.executemany(insert_sql, batch, conn=conn)
                if cursor.rowcount < 0:
                    raise RuntimeError("Database did not report how many player-stat rows were inserted")
                inserted += cursor.rowcount
                batch.clear()

        if batch:
            cursor = db.executemany(insert_sql, batch, conn=conn)
            if cursor.rowcount < 0:
                raise RuntimeError("Database did not report how many player-stat rows were inserted")
            inserted += cursor.rowcount

    return {
        "rows_read": rows_read,
        "inserted": inserted,
        "existing_skipped": rows_read - inserted,
    }

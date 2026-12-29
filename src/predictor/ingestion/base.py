"""Shared ingestion helpers: canonical teams/aliases, match/odds upserts, run logging."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta
from typing import Any

from ..db import Database
from ..ids import canonical_team_id, deterministic_match_id, ensure_utc, utcnow


def resolve_or_create_team(
    db: Database,
    *,
    league_code: str,
    source_name: str,
    raw_name: str,
    conn: Any | None = None,
) -> str:
    """Resolve raw alias -> canonical team_id, creating team & alias idempotently if new."""
    cleaned = raw_name.strip()
    if not cleaned:
        raise ValueError("Team name cannot be empty")
    alias = db.fetchone(
        """
        SELECT canonical_team_id
        FROM team_aliases
        WHERE league_code = ? AND source_name = ? AND raw_alias = ?
        """,
        (league_code, source_name, cleaned),
        conn=conn,
    )
    if alias is not None:
        return str(alias["canonical_team_id"])

    team_id = canonical_team_id(league_code, cleaned)
    existing_team = db.fetchone(
        "SELECT team_id FROM teams WHERE team_id = ?",
        (team_id,),
        conn=conn,
    )
    if existing_team is None:
        db.execute(
            """
            INSERT INTO teams (team_id, league_code, name, short_name, is_active)
            VALUES (?, ?, ?, ?, ?)
            """,
            (team_id, league_code, cleaned, cleaned[:24], True),
            conn=conn,
        )

    db.execute(
        """
        INSERT INTO team_aliases (league_code, canonical_team_id, source_name, raw_alias)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (league_code, source_name, raw_alias) DO NOTHING
        """,
        (league_code, team_id, source_name, cleaned),
        conn=conn,
    )
    return team_id


def find_match_by_source_or_teams(
    db: Database,
    *,
    league_code: str,
    source_name: str,
    external_match_id: str | None,
    home_team_id: str,
    away_team_id: str,
    kickoff_at: datetime,
    window_hours: int = 36,
    conn: Any | None = None,
) -> str | None:
    """Find an existing canonical match_id by source ID or (teams + kickoff window)."""
    if external_match_id:
        row = db.fetchone(
            """
            SELECT match_id FROM match_source_ids
            WHERE source_name = ? AND external_match_id = ?
            """,
            (source_name, external_match_id),
            conn=conn,
        )
        if row is not None:
            return str(row["match_id"])

    ko = ensure_utc(kickoff_at)
    assert ko is not None
    lo = ko - timedelta(hours=window_hours)
    hi = ko + timedelta(hours=window_hours)
    row = db.fetchone(
        """
        SELECT match_id FROM matches
        WHERE league_code = ?
          AND home_team_id = ?
          AND away_team_id = ?
          AND kickoff_at >= ?
          AND kickoff_at <= ?
        ORDER BY kickoff_at ASC
        LIMIT 1
        """,
        (league_code, home_team_id, away_team_id, lo, hi),
        conn=conn,
    )
    return str(row["match_id"]) if row is not None else None


def upsert_match(
    db: Database,
    *,
    league_code: str,
    season: str,
    home_team_id: str,
    away_team_id: str,
    kickoff_at: datetime,
    status: str,
    source_name: str,
    external_match_id: str | None = None,
    matchday: int | None = None,
    home_score: int | None = None,
    away_score: int | None = None,
    home_score_reg: int | None = None,
    away_score_reg: int | None = None,
    went_to_ot: bool = False,
    finished_at: datetime | None = None,
    result_ingested_at: datetime | None = None,
    match_window_hours: int = 36,
    conn: Any | None = None,
) -> str:
    """Idempotently upsert a match and its external source ID mapping."""
    ko = ensure_utc(kickoff_at)
    assert ko is not None
    match_id = find_match_by_source_or_teams(
        db,
        league_code=league_code,
        source_name=source_name,
        external_match_id=external_match_id,
        home_team_id=home_team_id,
        away_team_id=away_team_id,
        kickoff_at=ko,
        window_hours=match_window_hours,
        conn=conn,
    )
    if match_id is None:
        match_id = deterministic_match_id(league_code, season, home_team_id, away_team_id, ko)

    fin = ensure_utc(finished_at)
    res_ing = ensure_utc(result_ingested_at)
    if status == "finished" and res_ing is None:
        res_ing = utcnow()

    existing = db.fetchone("SELECT match_id FROM matches WHERE match_id = ?", (match_id,), conn=conn)
    if existing is None:
        db.execute(
            """
            INSERT INTO matches (
              match_id, league_code, season, matchday, home_team_id, away_team_id,
              kickoff_at, finished_at, result_ingested_at, status,
              home_score, away_score, home_score_reg, away_score_reg, went_to_ot, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                match_id,
                league_code,
                season,
                matchday,
                home_team_id,
                away_team_id,
                ko,
                fin,
                res_ing,
                status,
                home_score,
                away_score,
                home_score_reg,
                away_score_reg,
                went_to_ot,
                utcnow(),
            ),
            conn=conn,
        )
    else:
        db.execute(
            """
            UPDATE matches
            SET season = ?,
                matchday = COALESCE(?, matchday),
                kickoff_at = ?,
                finished_at = COALESCE(?, finished_at),
                result_ingested_at = COALESCE(?, result_ingested_at),
                status = ?,
                home_score = COALESCE(?, home_score),
                away_score = COALESCE(?, away_score),
                home_score_reg = COALESCE(?, home_score_reg),
                away_score_reg = COALESCE(?, away_score_reg),
                went_to_ot = ?,
                updated_at = ?
            WHERE match_id = ?
            """,
            (
                season,
                matchday,
                ko,
                fin,
                res_ing,
                status,
                home_score,
                away_score,
                home_score_reg,
                away_score_reg,
                went_to_ot,
                utcnow(),
                match_id,
            ),
            conn=conn,
        )

    if external_match_id:
        db.execute(
            """
            INSERT INTO match_source_ids (match_id, source_name, external_match_id)
            VALUES (?, ?, ?)
            ON CONFLICT (source_name, external_match_id) DO NOTHING
            """,
            (match_id, source_name, external_match_id),
            conn=conn,
        )
    return match_id


def insert_odds_snapshot(
    db: Database,
    *,
    match_id: str,
    source_name: str,
    bookmaker: str,
    snapshot_kind: str,
    captured_at: datetime,
    market: str,
    selection: str,
    line_value: float | None,
    decimal_odds: float,
    is_benchmark: bool = False,
    conn: Any | None = None,
) -> bool:
    """Idempotently insert an odds snapshot; returns True if inserted."""
    if decimal_odds is None or float(decimal_odds) <= 1.0:
        return False
    lv = None if line_value is None else round(float(line_value), 2)
    cap = ensure_utc(captured_at)
    assert cap is not None
    if db.is_postgres:
        cur = db.execute(
            """
            INSERT INTO odds_snapshots (
              match_id, source_name, bookmaker, snapshot_kind, captured_at,
              market, selection, line_value, decimal_odds, is_benchmark
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT DO NOTHING
            """,
            (
                match_id,
                source_name,
                bookmaker,
                snapshot_kind,
                cap,
                market,
                selection,
                lv,
                round(float(decimal_odds), 4),
                is_benchmark,
            ),
            conn=conn,
        )
    else:
        cur = db.execute(
            """
            INSERT OR IGNORE INTO odds_snapshots (
              match_id, source_name, bookmaker, snapshot_kind, captured_at,
              market, selection, line_value, decimal_odds, is_benchmark
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                match_id,
                source_name,
                bookmaker,
                snapshot_kind,
                cap,
                market,
                selection,
                lv,
                round(float(decimal_odds), 4),
                is_benchmark,
            ),
            conn=conn,
        )
    return bool(getattr(cur, "rowcount", 0) and cur.rowcount > 0)


def start_ingestion_run(
    db: Database,
    *,
    source_name: str,
    sport_family: str | None = None,
    league_code: str | None = None,
    details: dict[str, Any] | None = None,
) -> str:
    ingestion_id = str(uuid.uuid4())
    db.execute(
        """
        INSERT INTO ingestion_runs (
          ingestion_id, source_name, sport_family, league_code, started_at, status, details_json
        ) VALUES (?, ?, ?, ?, ?, 'running', ?)
        """,
        (
            ingestion_id,
            source_name,
            sport_family,
            league_code,
            utcnow(),
            json.dumps(details or {}, sort_keys=True),
        ),
    )
    return ingestion_id


def finish_ingestion_run(
    db: Database,
    *,
    ingestion_id: str,
    status: str,
    rows_upserted: int = 0,
    credits_used: int | None = None,
    credits_remaining: int | None = None,
    message: str = "",
    details: dict[str, Any] | None = None,
) -> None:
    db.execute(
        """
        UPDATE ingestion_runs
        SET finished_at = ?, status = ?, rows_upserted = ?,
            credits_used = ?, credits_remaining = ?, message = ?, details_json = ?
        WHERE ingestion_id = ?
        """,
        (
            utcnow(),
            status,
            rows_upserted,
            credits_used,
            credits_remaining,
            message,
            json.dumps(details or {}, sort_keys=True),
            ingestion_id,
        ),
    )

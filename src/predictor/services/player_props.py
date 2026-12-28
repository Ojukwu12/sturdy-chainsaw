"""Read-only player market projections using point-in-time player game logs."""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any, Sequence

from ..db import Database
from ..models.player_props import project_player_market

_HISTORY_COLUMNS = (
    "game_id",
    "player_name",
    "game_datetime_est",
    "num_minutes",
    "points",
    "rebounds_total",
    "assists",
    "steals",
    "blocks",
)


def forecast_player_markets(
    db: Database,
    *,
    league_code: str,
    player_id: str,
    markets: Sequence[str],
    as_of_cutoff: datetime,
    lines: dict[str, float],
    lookback_games: int = 10,
    minimum_games: int = 5,
) -> list[dict[str, Any]]:
    """Create unvalidated projections from this player's pre-cutoff game logs."""
    columns = ", ".join(_HISTORY_COLUMNS)
    history = db.fetchall(
        f"""
        SELECT {columns}
        FROM player_game_statistics
        WHERE league_code = ? AND person_id = ?
        """,
        (league_code, player_id),
    )
    return [
        asdict(
            project_player_market(
                history,
                player_id=player_id,
                market=market,
                as_of_cutoff=as_of_cutoff,
                line_value=lines.get(market),
                lookback_games=lookback_games,
                minimum_games=minimum_games,
            )
        )
        for market in markets
    ]

"""Conservative rolling-baseline projections for NBA player box-score markets."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

_MARKET_COLUMNS = {
    "points": "points",
    "rebounds": "rebounds_total",
    "assists": "assists",
    "steals": "steals",
    "blocks": "blocks",
    "minutes_played": "num_minutes",
}
_COUNT_MARKETS = frozenset({"points", "rebounds", "assists", "steals", "blocks"})
_EASTERN = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class PlayerMarketProjection:
    player_id: str
    player_name: str | None
    market: str
    as_of_cutoff: str
    status: str
    method: str
    training_games: int
    projected_value: float | None
    line_value: float | None
    probability_over: float | None
    probability_under: float | None
    probability_push: float | None
    history_start: str | None
    history_end: str | None


def _as_utc(value: datetime | str) -> datetime:
    parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=_EASTERN)
    return parsed.astimezone(timezone.utc)


def project_player_market(
    history: Iterable[Mapping[str, Any]],
    *,
    player_id: str,
    market: str,
    as_of_cutoff: datetime,
    line_value: float | None = None,
    lookback_games: int = 10,
    minimum_games: int = 5,
) -> PlayerMarketProjection:
    """Project a player's market from only completed games before the cutoff.

    This empirical baseline is intentionally labeled unvalidated. It provides a
    projection and line probabilities, not an edge claim or availability model.
    Naive source timestamps are interpreted as America/New_York wall time,
    matching the source's ``gameDateTimeEst`` field.
    """
    column = _MARKET_COLUMNS.get(market)
    if column is None:
        raise ValueError(f"Unsupported player market: {market}")
    if not player_id.strip():
        raise ValueError("player_id is required")
    if as_of_cutoff.tzinfo is None or as_of_cutoff.utcoffset() is None:
        raise ValueError("as_of_cutoff must be timezone-aware")
    if lookback_games < 1:
        raise ValueError("lookback_games must be greater than zero")
    if minimum_games < 1 or minimum_games > lookback_games:
        raise ValueError("minimum_games must be between 1 and lookback_games")
    if line_value is not None:
        line_value = float(line_value)
        if not math.isfinite(line_value) or line_value < 0:
            raise ValueError("line_value must be finite and non-negative")

    cutoff = as_of_cutoff.astimezone(timezone.utc)
    eligible: list[tuple[datetime, str, float, str | None]] = []
    for row in history:
        game_id = str(row.get("game_id") or "")
        raw_timestamp = row.get("game_datetime_est")
        if not raw_timestamp:
            raise ValueError(f"Player history row {game_id!r} is missing game_datetime_est")
        played_at = _as_utc(str(raw_timestamp))
        if played_at >= cutoff:
            continue
        raw_value = row.get(column)
        if raw_value is None:
            continue
        value = float(raw_value)
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"Player history row {game_id!r} has an invalid {market} value")
        if market != "minutes_played":
            raw_minutes = row.get("num_minutes")
            if raw_minutes is None:
                continue
            minutes = float(raw_minutes)
            if not math.isfinite(minutes) or minutes < 0:
                raise ValueError(f"Player history row {game_id!r} has invalid num_minutes")
            if minutes == 0:
                continue
        eligible.append((played_at, game_id, value, row.get("player_name")))

    eligible.sort(key=lambda item: (item[0], item[1]))
    recent = eligible[-lookback_games:]
    cutoff_iso = cutoff.isoformat().replace("+00:00", "Z")
    name = next((str(row[3]) for row in reversed(recent) if row[3]), None)
    if len(recent) < minimum_games:
        return PlayerMarketProjection(
            player_id=player_id,
            player_name=name,
            market=market,
            as_of_cutoff=cutoff_iso,
            status="insufficient_data",
            method="rolling_empirical_v1",
            training_games=len(recent),
            projected_value=None,
            line_value=line_value,
            probability_over=None,
            probability_under=None,
            probability_push=None,
            history_start=None,
            history_end=None,
        )

    weighted_values: list[tuple[float, float]] = []
    total_weight = 0.0
    for age, row in enumerate(reversed(recent)):
        value = row[2]
        weight = 0.5 ** (age / 5.0)
        weighted_values.append((value, weight))
        total_weight += weight
    projected = sum(value * weight for value, weight in weighted_values) / total_weight

    probability_over: float | None = None
    probability_under: float | None = None
    probability_push: float | None = None
    if line_value is not None:
        over_weight = under_weight = push_weight = 0.0
        for row, value_weight in zip(reversed(recent), weighted_values):
            value = row[2]
            weight = value_weight[1]
            if value > line_value:
                over_weight += weight
            elif value < line_value:
                under_weight += weight
            else:
                push_weight += weight

        if market in _COUNT_MARKETS and line_value.is_integer():
            smoothing = 0.5
            denominator = total_weight + 3 * smoothing
            probability_over = (over_weight + smoothing) / denominator
            probability_under = (under_weight + smoothing) / denominator
            probability_push = (push_weight + smoothing) / denominator
        else:
            smoothing = 0.5
            denominator = total_weight + 2 * smoothing
            probability_over = (over_weight + smoothing) / denominator
            probability_under = (under_weight + smoothing) / denominator
            probability_push = 0.0

    return PlayerMarketProjection(
        player_id=player_id,
        player_name=name,
        market=market,
        as_of_cutoff=cutoff_iso,
        status="unvalidated",
        method="rolling_empirical_v1",
        training_games=len(recent),
        projected_value=round(projected, 4),
        line_value=line_value,
        probability_over=(
            round(probability_over, 6) if probability_over is not None else None
        ),
        probability_under=(
            round(probability_under, 6) if probability_under is not None else None
        ),
        probability_push=(
            round(probability_push, 6) if probability_push is not None else None
        ),
        history_start=recent[0][0].isoformat().replace("+00:00", "Z"),
        history_end=recent[-1][0].isoformat().replace("+00:00", "Z"),
    )

"""Strict anti-leakage (point-in-time) query helpers.

All training, odds lookup, and team-news lookups MUST pass through these functions
so no row with entered_at > as_of_cutoff, captured_at > as_of_cutoff, or
uncompleted match status can ever leak into a forecast or backtest.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .db import Database
from .ids import ensure_utc


@dataclass(frozen=True)
class TeamNewsAdjustment:
    attack_mult: float = 1.0
    defense_mult: float = 1.0
    pace_mult: float = 1.0
    event_count: int = 0
    event_ids: tuple[int, ...] = ()


def get_finished_matches_as_of(
    db: Database,
    *,
    league_code: str,
    as_of_cutoff: datetime,
    match_duration_buffer_min: int = 180,
    train_start: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return finished matches strictly completed & known on or before as_of_cutoff."""
    cutoff = ensure_utc(as_of_cutoff)
    assert cutoff is not None
    safe_kickoff_cutoff = cutoff - timedelta(minutes=match_duration_buffer_min)

    sql = """
        SELECT *
        FROM matches
        WHERE league_code = ?
          AND status = 'finished'
          AND home_score IS NOT NULL
          AND away_score IS NOT NULL
          AND (
            (finished_at IS NOT NULL AND finished_at <= ?)
            OR (finished_at IS NULL AND kickoff_at <= ?)
          )
          AND (result_ingested_at IS NULL OR result_ingested_at <= ?)
    """
    params: list[Any] = [league_code, cutoff, safe_kickoff_cutoff, cutoff]
    if train_start is not None:
        sql += " AND kickoff_at >= ?"
        params.append(ensure_utc(train_start))
    sql += " ORDER BY kickoff_at ASC, match_id ASC"
    return db.fetchall(sql, params)


def get_odds_snapshots_as_of(
    db: Database,
    *,
    match_id: str,
    as_of_cutoff: datetime,
    snapshot_kinds: tuple[str, ...] = ("forecast_time", "poll", "opening"),
    max_snapshot_age_min: int = 180,
    bookmaker_priority: tuple[str, ...] = ("pinnacle", "betfair_ex_eu", "market_avg"),
) -> dict[tuple[str, str, float | None], dict[str, Any]]:
    """Return latest eligible pre-match odds snapshot per (market, selection, line_value).

    Never returns 'closing' odds unless explicitly requested by the scoring engine.
    Enforces captured_at <= as_of_cutoff.
    """
    cutoff = ensure_utc(as_of_cutoff)
    assert cutoff is not None
    if not snapshot_kinds:
        return {}
    placeholders = ",".join("?" for _ in snapshot_kinds)
    rows = db.fetchall(
        f"""
        SELECT *
        FROM odds_snapshots
        WHERE match_id = ?
          AND snapshot_kind IN ({placeholders})
          AND captured_at <= ?
        ORDER BY captured_at DESC, snapshot_id DESC
        """,
        (match_id, *snapshot_kinds, cutoff),
    )
    priority_map = {bk.lower(): idx for idx, bk in enumerate(bookmaker_priority)}
    chosen: dict[tuple[str, str, float | None], dict[str, Any]] = {}
    for row in rows:
        line_val = None if row["line_value"] is None else round(float(row["line_value"]), 2)
        key = (row["market"], row["selection"], line_val)
        captured = ensure_utc(row["captured_at"])
        assert captured is not None
        age_min = (cutoff - captured).total_seconds() / 60.0
        row_copy = dict(row)
        row_copy["line_value"] = line_val
        row_copy["age_min"] = age_min
        row_copy["price_status"] = "captured" if age_min <= max_snapshot_age_min else "stale_snapshot"
        row_prio = priority_map.get(str(row["bookmaker"]).lower(), len(priority_map) + 1)
        prev = chosen.get(key)
        if prev is None:
            row_copy["_prio"] = row_prio
            chosen[key] = row_copy
        else:
            prev_cap = ensure_utc(prev["captured_at"])
            assert prev_cap is not None
            # Prefer fresher snapshot when same priority; prefer higher-priority bookmaker if both non-stale
            prev_fresh = prev["price_status"] == "captured"
            cur_fresh = row_copy["price_status"] == "captured"
            if (cur_fresh and not prev_fresh) or (
                cur_fresh == prev_fresh and row_prio < prev["_prio"]
            ):
                row_copy["_prio"] = row_prio
                chosen[key] = row_copy
    for v in chosen.values():
        v.pop("_prio", None)
    return chosen


def get_closing_odds(
    db: Database,
    *,
    match_id: str,
    benchmark_source: str = "pinnacle",
    fallback_benchmark: str = "market_avg",
) -> dict[tuple[str, float | None], list[dict[str, Any]]]:
    """Return closing odds grouped by (market, line_value) strictly for scoring."""
    rows = db.fetchall(
        """
        SELECT *
        FROM odds_snapshots
        WHERE match_id = ?
          AND snapshot_kind = 'closing'
        ORDER BY is_benchmark DESC, captured_at DESC, snapshot_id DESC
        """,
        (match_id,),
    )
    by_group_book: dict[tuple[str, float | None, str], list[dict[str, Any]]] = {}
    for row in rows:
        line_val = None if row["line_value"] is None else round(float(row["line_value"]), 2)
        bk = str(row["bookmaker"]).lower()
        by_group_book.setdefault((row["market"], line_val, bk), []).append(dict(row))

    groups: set[tuple[str, float | None]] = {(m, lv) for (m, lv, _bk) in by_group_book}
    result: dict[tuple[str, float | None], list[dict[str, Any]]] = {}
    for m, lv in groups:
        if (m, lv, benchmark_source.lower()) in by_group_book:
            selected_rows = by_group_book[(m, lv, benchmark_source.lower())]
        elif (m, lv, fallback_benchmark.lower()) in by_group_book:
            selected_rows = by_group_book[(m, lv, fallback_benchmark.lower())]
        else:
            # Pick whichever bookmaker has the most selections for this market+line
            candidates = [
                v for (gm, glv, _gbk), v in by_group_book.items() if gm == m and glv == lv
            ]
            selected_rows = max(candidates, key=len) if candidates else []
        # Deduplicate per selection keeping latest captured_at
        dedup: dict[str, dict[str, Any]] = {}
        for r in selected_rows:
            dedup.setdefault(r["selection"], r)
        result[(m, lv)] = list(dedup.values())
    return result


def get_team_news_as_of(
    db: Database,
    *,
    match_id: str,
    as_of_cutoff: datetime,
) -> list[dict[str, Any]]:
    """Return active (non-superseded, non-retracted) team news visible at as_of_cutoff.

    Strictly filters entered_at <= as_of_cutoff AND effective_at <= as_of_cutoff
    to block retroactive leakage.
    """
    cutoff = ensure_utc(as_of_cutoff)
    assert cutoff is not None
    rows = db.fetchall(
        """
        SELECT *
        FROM team_news_events
        WHERE match_id = ?
          AND entered_at <= ?
          AND effective_at <= ?
        ORDER BY entered_at ASC, event_id ASC
        """,
        (match_id, cutoff, cutoff),
    )
    superseded_ids: set[int] = set()
    for r in rows:
        if r.get("supersedes_event_id") is not None:
            superseded_ids.add(int(r["supersedes_event_id"]))
    active: list[dict[str, Any]] = []
    for r in rows:
        if int(r["event_id"]) in superseded_ids:
            continue
        if bool(r.get("is_retracted")) or r.get("event_type") == "retraction":
            continue
        item = dict(r)
        if isinstance(item.get("payload_json"), str):
            try:
                item["payload_json"] = json.loads(item["payload_json"])
            except Exception:
                pass
        active.append(item)
    return active


def compute_team_news_adjustment(
    events: list[dict[str, Any]],
    *,
    team_id: str,
    min_mult: float = 0.70,
    max_mult: float = 1.35,
    enabled: bool = True,
) -> TeamNewsAdjustment:
    """Combine active team news multipliers for a team with strict clamping."""
    if not enabled:
        return TeamNewsAdjustment()
    att = 1.0
    dfn = 1.0
    pace = 1.0
    ids: list[int] = []
    for ev in events:
        if ev["team_id"] != team_id:
            continue
        att *= float(ev.get("attack_mult", 1.0))
        dfn *= float(ev.get("defense_mult", 1.0))
        pace *= float(ev.get("pace_mult", 1.0))
        ids.append(int(ev["event_id"]))
    if not ids:
        return TeamNewsAdjustment()
    return TeamNewsAdjustment(
        attack_mult=max(min_mult, min(max_mult, att)),
        defense_mult=max(min_mult, min(max_mult, dfn)),
        pace_mult=max(0.80, min(1.20, pace)),
        event_count=len(ids),
        event_ids=tuple(ids),
    )

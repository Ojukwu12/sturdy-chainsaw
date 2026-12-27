"""Exact settlement engine covering binary, push, and quarter-line split settlements."""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class SettlementResult:
    status: str  # 'win' | 'half_win' | 'push' | 'half_loss' | 'loss' | 'void'
    outcome_realized: float | None  # 1.0, 0.75, 0.5, 0.25, 0.0, or None for push/void


def _margin_to_single(margin: float) -> float:
    if margin > 1e-9:
        return 1.0
    if abs(margin) <= 1e-9:
        return 0.5
    return 0.0


def _settle_handicap_or_total(margin: float, line: float) -> SettlementResult:
    frac = abs(line) - math.floor(abs(line))
    is_quarter = abs(frac - 0.25) < 1e-6 or abs(frac - 0.75) < 1e-6
    if not is_quarter:
        if margin > 1e-9:
            return SettlementResult("win", 1.0)
        if abs(margin) <= 1e-9:
            return SettlementResult("push", None)
        return SettlementResult("loss", 0.0)

    # Quarter line: split half stake on line-0.25 and line+0.25 -> margin shifts by ±0.25
    r1 = _margin_to_single(margin - 0.25)
    r2 = _margin_to_single(margin + 0.25)
    avg = 0.5 * (r1 + r2)
    if avg > 0.99:
        return SettlementResult("win", 1.0)
    if avg > 0.70:
        return SettlementResult("half_win", 0.75)
    if avg > 0.45:
        return SettlementResult("push", None)
    if avg > 0.20:
        return SettlementResult("half_loss", 0.25)
    return SettlementResult("loss", 0.0)


def settle_selection(
    *,
    market: str,
    selection: str,
    line_value: float | None,
    home_score: int | None,
    away_score: int | None,
    match_status: str = "finished",
    home_half_score: int | None = None,
    away_half_score: int | None = None,
    home_corners: int | None = None,
    away_corners: int | None = None,
    home_first_half_corners: int | None = None,
    away_first_half_corners: int | None = None,
    period_scores: dict[str, int | None] | None = None,
) -> SettlementResult:
    """Settle a single forecast selection against realized final scores."""
    if match_status != "finished" or home_score is None or away_score is None:
        return SettlementResult("void", None)

    hs = int(home_score)
    asc = int(away_score)
    tot = hs + asc
    diff = hs - asc
    mkt = market.lower()
    sel = selection.lower()

    if mkt in ("1x2",):
        actual = "home" if diff > 0 else ("draw" if diff == 0 else "away")
        return SettlementResult("win", 1.0) if sel == actual else SettlementResult("loss", 0.0)

    if mkt == "moneyline":
        if diff == 0:
            return SettlementResult("push", None)
        actual = "home" if diff > 0 else "away"
        return SettlementResult("win", 1.0) if sel == actual else SettlementResult("loss", 0.0)

    if mkt == "double_chance":
        won = (
            (sel == "1x" and diff >= 0)
            or (sel == "12" and diff != 0)
            or (sel == "x2" and diff <= 0)
        )
        return SettlementResult("win", 1.0) if won else SettlementResult("loss", 0.0)

    if mkt == "btts":
        both = hs > 0 and asc > 0
        won = (sel == "yes" and both) or (sel == "no" and not both)
        return SettlementResult("win", 1.0) if won else SettlementResult("loss", 0.0)

    if mkt == "clean_sheet_home":
        cs = asc == 0
        won = (sel == "yes" and cs) or (sel == "no" and not cs)
        return SettlementResult("win", 1.0) if won else SettlementResult("loss", 0.0)

    if mkt == "clean_sheet_away":
        cs = hs == 0
        won = (sel == "yes" and cs) or (sel == "no" and not cs)
        return SettlementResult("win", 1.0) if won else SettlementResult("loss", 0.0)

    if mkt == "correct_score":
        return SettlementResult("win", 1.0) if sel == f"{hs}-{asc}" else SettlementResult("loss", 0.0)

    if mkt == "totals":
        if line_value is None:
            return SettlementResult("void", None)
        lv = float(line_value)
        margin = (tot - lv) if sel == "over" else (lv - tot)
        return _settle_handicap_or_total(margin, lv)

    if mkt in ("first_half_totals", "second_half_totals"):
        if line_value is None or home_half_score is None or away_half_score is None:
            return SettlementResult("void", None)
        half_total = int(home_half_score) + int(away_half_score)
        if mkt == "second_half_totals":
            half_total = tot - half_total
        lv = float(line_value)
        margin = (half_total - lv) if sel == "over" else (lv - half_total)
        return _settle_handicap_or_total(margin, lv)

    if mkt in ("corners_totals", "first_half_corners_totals"):
        if line_value is None:
            return SettlementResult("void", None)
        if mkt == "corners_totals":
            if home_corners is None or away_corners is None:
                return SettlementResult("void", None)
            total_corners = int(home_corners) + int(away_corners)
        else:
            if home_first_half_corners is None or away_first_half_corners is None:
                return SettlementResult("void", None)
            total_corners = int(home_first_half_corners) + int(away_first_half_corners)
        lv = float(line_value)
        margin = (total_corners - lv) if sel == "over" else (lv - total_corners)
        return _settle_handicap_or_total(margin, lv)

    quarter_market = mkt.split("_")
    if len(quarter_market) == 3 and quarter_market[0] == "quarter" and quarter_market[1] in ("1", "2", "3", "4"):
        quarter = int(quarter_market[1])
        scores = period_scores or {}
        q_home = scores.get(f"home_q{quarter}_score")
        q_away = scores.get(f"away_q{quarter}_score")
        if q_home is None or q_away is None:
            return SettlementResult("void", None)
        q_diff = int(q_home) - int(q_away)
        if quarter_market[2] == "moneyline":
            actual = "home" if q_diff > 0 else ("draw" if q_diff == 0 else "away")
            return SettlementResult("win", 1.0) if sel == actual else SettlementResult("loss", 0.0)
        if quarter_market[2] == "totals" and line_value is not None:
            q_total = int(q_home) + int(q_away)
            lv = float(line_value)
            margin = (q_total - lv) if sel == "over" else (lv - q_total)
            return _settle_handicap_or_total(margin, lv)

    if mkt == "team_total_home":
        if line_value is None:
            return SettlementResult("void", None)
        lv = float(line_value)
        margin = (hs - lv) if sel == "over" else (lv - hs)
        return _settle_handicap_or_total(margin, lv)

    if mkt == "team_total_away":
        if line_value is None:
            return SettlementResult("void", None)
        lv = float(line_value)
        margin = (asc - lv) if sel == "over" else (lv - asc)
        return _settle_handicap_or_total(margin, lv)

    if mkt in ("asian_handicap", "spread"):
        if line_value is None:
            return SettlementResult("void", None)
        lv = float(line_value)
        # line_value is expressed from the selected team's perspective
        margin = (diff + lv) if sel == "home" else (-diff + lv)
        return _settle_handicap_or_total(margin, lv)

    return SettlementResult("void", None)

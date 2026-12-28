"""Read-only scoring engine: proper scoring rules, vig-removed benchmarks, calibration bands."""

from __future__ import annotations

import math
from typing import Any

from ..as_of import get_closing_odds
from ..config import AppConfig
from ..db import Database
from ..ids import utcnow
from .settlement import settle_selection
from .vig import remove_vig, vig_margin


def brier_component(prob: float, outcome: float) -> float:
    return (prob - outcome) ** 2


def log_loss_component(prob: float, outcome: float, eps: float = 1e-15) -> float:
    p = max(eps, min(1.0 - eps, prob))
    return -(outcome * math.log(p) + (1.0 - outcome) * math.log(1.0 - p))


def rps_1x2(probs_hda: tuple[float, float, float], outcome_hda: tuple[int, int, int]) -> float:
    """Ranked Probability Score for ordered 1X2 football outcomes (H, D, A)."""
    c1 = probs_hda[0] - outcome_hda[0]
    c2 = (probs_hda[0] + probs_hda[1]) - (outcome_hda[0] + outcome_hda[1])
    return 0.5 * (c1 * c1 + c2 * c2)


def score_forecasts(
    db: Database,
    cfg: AppConfig,
    *,
    table: str = "forecasts",
    run_id: str | None = None,
    league_code: str | None = None,
) -> dict[str, Any]:
    """Score finished-match forecasts into separate forecast_scores / backtest_forecast_scores table."""
    if table not in ("forecasts", "backtest_forecasts"):
        raise ValueError(f"Unsupported forecast table: {table}")
    score_table = "forecast_scores" if table == "forecasts" else "backtest_forecast_scores"

    benchmark_primary = str(cfg.clv.get("primary_benchmark", "pinnacle"))
    benchmark_fallback = str(cfg.clv.get("fallback_benchmark", "market_avg"))
    scoring_version = str(cfg.governance.get("scoring_version", "v2.0"))

    where = ["m.status = 'finished'", "m.home_score IS NOT NULL", "m.away_score IS NOT NULL"]
    params: list[Any] = []
    if run_id is not None:
        where.append("f.run_id = ?")
        params.append(run_id)
    if league_code is not None:
        where.append("f.league_code = ?")
        params.append(league_code)

    sql = f"""
        SELECT f.*, m.home_score, m.away_score, m.status AS match_status, lr.sport_family,
               m.home_half_score, m.away_half_score, m.home_corners, m.away_corners,
               m.home_first_half_corners, m.away_first_half_corners,
               m.home_q1_score, m.away_q1_score, m.home_q2_score, m.away_q2_score,
               m.home_q3_score, m.away_q3_score, m.home_q4_score, m.away_q4_score
        FROM {table} f
        JOIN matches m ON m.match_id = f.match_id
        JOIN league_registry lr ON lr.league_code = f.league_code
        WHERE {' AND '.join(where)}
        ORDER BY f.match_id ASC, f.market ASC, f.selection ASC
    """
    rows = db.fetchall(sql, params)
    if not rows:
        return {"scored_count": 0, "skipped_already_scored": 0, "score_table": score_table}

    # Precompute 1X2 RPS per (run_id, match_id)
    hda_probs: dict[tuple[str, str], dict[str, float]] = {}
    hda_scores: dict[tuple[str, str], tuple[int, int]] = {}
    for r in rows:
        if r["market"] == "1x2":
            key = (r["run_id"], r["match_id"])
            hda_probs.setdefault(key, {})[r["selection"]] = float(r["probability"])
            hda_scores[key] = (int(r["home_score"]), int(r["away_score"]))

    rps_map: dict[tuple[str, str], float] = {}
    for key, pmap in hda_probs.items():
        if {"home", "draw", "away"}.issubset(pmap):
            hs, asc = hda_scores[key]
            out = (1, 0, 0) if hs > asc else ((0, 1, 0) if hs == asc else (0, 0, 1))
            rps_map[key] = rps_1x2((pmap["home"], pmap["draw"], pmap["away"]), out)

    closing_cache: dict[str, dict[tuple[str, float | None], list[dict[str, Any]]]] = {}
    scored_count = 0
    skipped = 0
    now = utcnow()

    with db.connect() as conn:
        for r in rows:
            fid = r["forecast_id"]
            exists = db.fetchone(
                f"""
                SELECT forecast_id FROM {score_table}
                WHERE forecast_id = ? AND benchmark_source = ? AND scoring_version = ?
                """,
                (fid, benchmark_primary, scoring_version),
                conn=conn,
            )
            if exists is not None:
                skipped += 1
                continue

            sport_family = r["sport_family"]
            vig_primary = str(cfg.sport(sport_family)["vig_method_primary"])
            settlement = settle_selection(
                market=r["market"],
                selection=r["selection"],
                line_value=r["line_value"],
                home_score=r["home_score"],
                away_score=r["away_score"],
                match_status=r["match_status"],
                home_half_score=r["home_half_score"],
                away_half_score=r["away_half_score"],
                home_corners=r["home_corners"],
                away_corners=r["away_corners"],
                home_first_half_corners=r["home_first_half_corners"],
                away_first_half_corners=r["away_first_half_corners"],
                period_scores={
                    f"{side}_q{quarter}_score": r[f"{side}_q{quarter}_score"]
                    for side in ("home", "away")
                    for quarter in range(1, 5)
                },
            )
            prob = float(r["probability"])
            if settlement.outcome_realized is not None:
                brier = brier_component(prob, settlement.outcome_realized)
                ll = log_loss_component(prob, settlement.outcome_realized)
            else:
                brier = None
                ll = None

            rps = rps_map.get((r["run_id"], r["match_id"])) if r["market"] == "1x2" else None

            mid = r["match_id"]
            if mid not in closing_cache:
                closing_cache[mid] = get_closing_odds(
                    db,
                    match_id=mid,
                    benchmark_source=benchmark_primary,
                    fallback_benchmark=benchmark_fallback,
                )
            lv_key = None if r["line_value"] is None else round(float(r["line_value"]), 2)
            # For closing Asian handicap/spread lookup, match exact market + exact line_value
            c_group = closing_cache[mid].get((r["market"], lv_key), [])
            c_bk = c_odds = c_ts = c_lv = None
            margin_val = fp_pow = fp_shin = fp_prop = fp_prim = None
            clv_ratio = clv_edge = None

            if len(c_group) >= 2:
                ordered = sorted(c_group, key=lambda x: x["selection"])
                odds_vec = [float(x["decimal_odds"]) for x in ordered]
                sel_idx = next((i for i, x in enumerate(ordered) if x["selection"] == r["selection"]), None)
                if sel_idx is not None:
                    chosen = ordered[sel_idx]
                    c_bk = chosen["bookmaker"]
                    c_odds = float(chosen["decimal_odds"])
                    c_lv = None if chosen["line_value"] is None else float(chosen["line_value"])
                    c_ts = chosen["captured_at"]
                    try:
                        margin_val = vig_margin(odds_vec)
                        p_pow = remove_vig(odds_vec, "power")
                        p_shin = remove_vig(odds_vec, "shin")
                        p_prop = remove_vig(odds_vec, "proportional")
                        fp_pow = p_pow[sel_idx]
                        fp_shin = p_shin[sel_idx]
                        fp_prop = p_prop[sel_idx]
                        fp_prim = {"power": fp_pow, "shin": fp_shin, "proportional": fp_prop}[vig_primary]
                    except ValueError:
                        pass

                    if r["odds_at_forecast"] is not None and float(r["odds_at_forecast"]) > 1.0:
                        o_fc = float(r["odds_at_forecast"])
                        clv_ratio = o_fc / c_odds
                        if fp_prim is not None:
                            clv_edge = (o_fc * fp_prim) - 1.0

            db.execute(
                f"""
                INSERT INTO {score_table} (
                  forecast_id, benchmark_source, scoring_version, closing_bookmaker,
                  closing_odds, closing_line_value, closing_odds_timestamp,
                  vig_method_primary, vig_margin, fair_prob_primary,
                  fair_prob_power, fair_prob_shin, fair_prob_proportional,
                  settlement_status, outcome_realized,
                  brier_component, log_loss_component, rps_component,
                  clv_odds_ratio, clv_fair_edge, scored_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid,
                    benchmark_primary,
                    scoring_version,
                    c_bk,
                    c_odds,
                    c_lv,
                    c_ts,
                    vig_primary,
                    margin_val,
                    fp_prim,
                    fp_pow,
                    fp_shin,
                    fp_prop,
                    settlement.status,
                    settlement.outcome_realized,
                    brier,
                    ll,
                    rps,
                    clv_ratio,
                    clv_edge,
                    now,
                ),
                conn=conn,
            )
            scored_count += 1

    return {"scored_count": scored_count, "skipped_already_scored": skipped, "score_table": score_table}


def compute_calibration_summary(
    db: Database,
    cfg: AppConfig,
    *,
    table: str = "forecasts",
    league_code: str | None = None,
    market: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Compute binned calibration bands, proper scoring averages, and edge-claim gate status."""
    score_table = "forecast_scores" if table == "forecasts" else "backtest_forecast_scores"
    edges = [float(x) for x in cfg.governance["calibration_bin_edges"]]
    min_band_n = int(cfg.governance["min_calibration_band_n"])
    min_edge_n = int(cfg.governance["min_sample_for_edge_claim"])

    where = ["s.outcome_realized IS NOT NULL"]
    params: list[Any] = []
    if league_code:
        where.append("f.league_code = ?")
        params.append(league_code)
    if market:
        where.append("f.market = ?")
        params.append(market)
    if run_id:
        where.append("f.run_id = ?")
        params.append(run_id)

    rows = db.fetchall(
        f"""
        SELECT f.probability, f.market, f.league_code, f.match_id, f.price_status,
               s.outcome_realized, s.brier_component, s.log_loss_component,
               s.settlement_status, s.rps_component, s.fair_prob_primary,
               s.clv_odds_ratio, s.clv_fair_edge
        FROM {table} f
        JOIN {score_table} s ON s.forecast_id = f.forecast_id
        WHERE {' AND '.join(where)}
        """,
        params,
    )

    n = len(rows)
    brier_vals = [float(r["brier_component"]) for r in rows if r["brier_component"] is not None]
    ll_vals = [float(r["log_loss_component"]) for r in rows if r["log_loss_component"] is not None]
    rps_vals = [float(r["rps_component"]) for r in rows if r["rps_component"] is not None]
    clv_vals = [float(r["clv_odds_ratio"]) for r in rows if r["clv_odds_ratio"] is not None]
    edge_vals = [float(r["clv_fair_edge"]) for r in rows if r["clv_fair_edge"] is not None]
    bench_brier_vals = [
        (float(r["fair_prob_primary"]) - float(r["outcome_realized"])) ** 2
        for r in rows
        if r["fair_prob_primary"] is not None and r["outcome_realized"] is not None
    ]
    bench_log_loss_vals = [
        log_loss_component(float(r["fair_prob_primary"]), float(r["outcome_realized"]))
        for r in rows
        if r["fair_prob_primary"] is not None and r["outcome_realized"] is not None
    ]

    clv_by_match: dict[str, list[float]] = {}
    for row in rows:
        ratio = row["clv_odds_ratio"]
        if ratio is not None and float(ratio) > 0.0:
            clv_by_match.setdefault(str(row["match_id"]), []).append(float(ratio))
    clv_match_means = [sum(values) / len(values) for values in clv_by_match.values()]
    clv_ci: tuple[float, float] | None = None
    if len(clv_match_means) >= 2:
        match_mean = sum(clv_match_means) / len(clv_match_means)
        variance = sum((value - match_mean) ** 2 for value in clv_match_means) / (
            len(clv_match_means) - 1
        )
        margin = 1.96 * math.sqrt(variance / len(clv_match_means))
        clv_ci = (match_mean - margin, match_mean + margin)

    bands: list[dict[str, Any]] = []
    for i in range(len(edges) - 1):
        lo, hi = edges[i], edges[i + 1]
        is_last = i == len(edges) - 2
        bucket = [
            r
            for r in rows
            if (lo <= float(r["probability"]) <= hi if is_last else lo <= float(r["probability"]) < hi)
        ]
        bn = len(bucket)
        if bn == 0:
            bands.append(
                {
                    "bin": f"[{lo:.2f}, {hi:.2f}{']' if is_last else ')'}",
                    "low": lo,
                    "high": hi,
                    "n": 0,
                    "sufficient_sample": False,
                    "pred_mean": None,
                    "hit_rate": None,
                    "win_rate": None,
                    "full_wins": 0,
                    "gap": None,
                }
            )
            continue
        p_mean = sum(float(r["probability"]) for r in bucket) / bn
        h_rate = sum(float(r["outcome_realized"]) for r in bucket) / bn
        full_wins = sum(r["settlement_status"] == "win" for r in bucket)
        bands.append(
            {
                "bin": f"[{lo:.2f}, {hi:.2f}{']' if is_last else ')'}",
                "low": lo,
                "high": hi,
                "n": bn,
                "sufficient_sample": bn >= min_band_n,
                "pred_mean": round(p_mean, 4),
                "hit_rate": round(h_rate, 4),
                "win_rate": round(full_wins / bn, 4),
                "full_wins": full_wins,
                "gap": round(h_rate - p_mean, 4),
            }
        )

    def _avg(vals: list[float]) -> float | None:
        return round(sum(vals) / len(vals), 5) if vals else None

    edge_claim_reasons: list[str] = []
    if n < min_edge_n:
        edge_claim_reasons.append("too_few_scored_forecasts")
    if len(clv_match_means) < min_edge_n:
        edge_claim_reasons.append("too_few_matches_with_clv")
    if clv_ci is None or clv_ci[0] <= 1.0:
        edge_claim_reasons.append("clv_not_significantly_above_one")

    return {
        "source_table": table,
        "n_scored": n,
        "min_sample_for_edge_claim": min_edge_n,
        "edge_claim_eligible": not edge_claim_reasons,
        "edge_claim_reasons": edge_claim_reasons,
        "min_calibration_band_n": min_band_n,
        "mean_brier": _avg(brier_vals),
        "benchmark_brier": _avg(bench_brier_vals),
        "mean_log_loss": _avg(ll_vals),
        "benchmark_log_loss": _avg(bench_log_loss_vals),
        "mean_rps_1x2": _avg(rps_vals),
        "mean_clv_odds_ratio": _avg(clv_vals),
        "clv_odds_ratio_ci95": (
            {
                "lower": round(clv_ci[0], 5),
                "upper": round(clv_ci[1], 5),
            }
            if clv_ci is not None
            else None
        ),
        "mean_clv_fair_edge": _avg(edge_vals),
        "n_with_clv": len(clv_vals),
        "n_matches_with_clv": len(clv_match_means),
        "bands": bands,
    }

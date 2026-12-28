"""Walk-forward backtest and one-shot frozen holdout runner (separate table)."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import datetime, timedelta
from statistics import median
from typing import Any

from ..as_of import (
    compute_team_news_adjustment,
    get_finished_matches_as_of,
    get_odds_snapshots_as_of,
    get_team_news_as_of,
)
from ..audit import (
    claim_holdout_run,
    has_holdout_been_evaluated,
    log_audit_event,
    release_holdout_run,
)
from ..config import AppConfig
from ..db import Database
from ..ids import (
    deterministic_forecast_id,
    deterministic_run_id,
    deterministic_seed,
    ensure_utc,
    format_iso,
    utcnow,
)
from ..models.registry import get_plugin
from ..scoring.engine import compute_calibration_summary, score_forecasts
from .forecast_runner import _insert_model_run


def get_season_readiness(
    db: Database,
    *,
    league_code: str,
    minimum_match_ratio: float,
) -> list[dict[str, Any]]:
    rows = db.fetchall(
        """
        SELECT season,
               SUM(CASE WHEN status <> 'cancelled' THEN 1 ELSE 0 END) AS total_matches,
               SUM(CASE WHEN status = 'finished'
                         AND home_score IS NOT NULL AND away_score IS NOT NULL
                        THEN 1 ELSE 0 END) AS finished_matches,
               SUM(CASE WHEN status IN ('scheduled', 'postponed') THEN 1 ELSE 0 END) AS open_matches,
               SUM(CASE WHEN status = 'finished'
                         AND (home_score IS NULL OR away_score IS NULL)
                        THEN 1 ELSE 0 END) AS invalid_finished_matches
        FROM matches
        WHERE league_code = ?
        GROUP BY season
        ORDER BY season ASC
        """,
        (league_code,),
    )
    accepted_counts: list[int] = []
    assessments: list[dict[str, Any]] = []
    for row in rows:
        total = int(row["total_matches"] or 0)
        finished = int(row["finished_matches"] or 0)
        open_matches = int(row["open_matches"] or 0)
        invalid_finished = int(row["invalid_finished_matches"] or 0)
        reasons: list[str] = []
        minimum_matches = 1
        if open_matches:
            reasons.append(f"{open_matches} scheduled or postponed fixtures remain")
        if invalid_finished:
            reasons.append(f"{invalid_finished} finished fixtures lack scores")
        if total == 0 or finished != total:
            if not reasons:
                reasons.append("season has no complete finished results")
        if len(accepted_counts) >= 3:
            minimum_matches = max(
                1,
                math.ceil(median(accepted_counts[-3:]) * minimum_match_ratio),
            )
            if finished < minimum_matches:
                reasons.append(
                    f"{finished} finished matches is below the {minimum_matches} "
                    f"required by the {minimum_match_ratio:.0%} prior-season coverage rule"
                )
        complete = not reasons
        assessments.append(
            {
                "season": str(row["season"]),
                "total_matches": total,
                "finished_matches": finished,
                "open_matches": open_matches,
                "minimum_matches_required": minimum_matches,
                "complete": complete,
                "reasons": reasons,
            }
        )
        if complete:
            accepted_counts.append(finished)
    return assessments


def _canonical_json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return format_iso(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _partition_seasons(
    seasons: list[str],
    max_seasons: int,
    warmup_seasons: int,
    holdout_seasons: int,
) -> tuple[list[str], list[str], list[str]]:
    """Cap at max_seasons; return (warmup, walk_forward, holdout)."""
    ordered = sorted(seasons)[-max_seasons:]
    if len(ordered) <= warmup_seasons + holdout_seasons:
        # Graceful fallback for small synthetic test sets
        ho = ordered[-holdout_seasons:] if holdout_seasons > 0 and len(ordered) > 1 else []
        rem = ordered[: len(ordered) - len(ho)]
        if len(rem) <= 1:
            return [], rem, ho
        return rem[:1], rem[1:], ho
    ho = ordered[-holdout_seasons:] if holdout_seasons > 0 else []
    pre = ordered[: len(ordered) - len(ho)]
    wu = pre[:warmup_seasons]
    wf = pre[warmup_seasons:]
    return wu, wf, ho


def _group_refit_batches(
    matches: list[dict[str, Any]],
    refit_mode: str,
    refit_step: int,
) -> list[list[dict[str, Any]]]:
    """Group target evaluation matches into refit batches strictly in chronological order."""
    if not matches:
        return []
    ordered = sorted(matches, key=lambda m: (ensure_utc(m["kickoff_at"]), m["match_id"]))
    step = max(1, int(refit_step or 1))
    if refit_mode == "matchday":
        # Group by (season, matchday) if available, otherwise calendar week
        batches: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for m in ordered:
            ko = ensure_utc(m["kickoff_at"])
            assert ko is not None
            if m.get("matchday") is not None:
                key = (m["season"], f"md_{int(m['matchday']):03d}")
            else:
                iso_yr, iso_wk, _ = ko.isocalendar()
                key = (m["season"], f"wk_{iso_yr}_{iso_wk:02d}")
            batches.setdefault(key, []).append(m)
        return [batches[k] for k in sorted(batches)]

    if refit_mode == "rolling_days":
        batches_list: list[list[dict[str, Any]]] = []
        cur_batch: list[dict[str, Any]] = []
        anchor = ensure_utc(ordered[0]["kickoff_at"])
        assert anchor is not None
        for m in ordered:
            ko = ensure_utc(m["kickoff_at"])
            assert ko is not None
            if (ko - anchor).days >= step and cur_batch:
                batches_list.append(cur_batch)
                cur_batch = [m]
                anchor = ko
            else:
                cur_batch.append(m)
        if cur_batch:
            batches_list.append(cur_batch)
        return batches_list

    # rolling_games
    return [ordered[i : i + step] for i in range(0, len(ordered), step)]


def _run_backtest_impl(
    db: Database,
    cfg: AppConfig,
    *,
    league_code: str,
    run_kind: str = "backtest",
    use_team_news: bool = False,
    allow_holdout_override: bool = False,
    actor: str = "system",
    persist: bool = True,
    tag: str = "",
) -> dict[str, Any]:
    """Run deterministic walk-forward backtest (or one-shot frozen holdout)."""
    if run_kind not in ("backtest", "holdout"):
        raise ValueError("run_kind must be 'backtest' or 'holdout'")

    league = db.fetchone("SELECT * FROM league_registry WHERE league_code = ?", (league_code,))
    if league is None:
        raise KeyError(f"League not found: {league_code}")

    if run_kind == "holdout":
        already = has_holdout_been_evaluated(db, league_code=league_code, config_hash=cfg.config_hash)
        if already and not allow_holdout_override:
            raise RuntimeError(
                f"Holdout already evaluated for {league_code} with config_hash={cfg.config_hash}. "
                "Re-running requires allow_holdout_override=True and writes an audit_log entry."
            )

    season_summaries = get_season_readiness(
        db,
        league_code=league_code,
        minimum_match_ratio=float(cfg.governance["holdout_min_completed_season_ratio"]),
    )
    all_seasons = [str(row["season"]) for row in season_summaries if row["complete"]]
    if not all_seasons:
        return {"league_code": league_code, "run_kind": run_kind, "status": "no_data", "n_forecasts": 0}

    wu_seasons, wf_seasons, ho_seasons = _partition_seasons(
        all_seasons,
        int(cfg.backtest["max_seasons"]),
        int(cfg.backtest["warmup_seasons"]),
        int(cfg.backtest["holdout_seasons"]),
    )
    target_seasons = ho_seasons if run_kind == "holdout" else wf_seasons
    if not target_seasons:
        return {
            "league_code": league_code,
            "run_kind": run_kind,
            "status": "insufficient_seasons",
            "seasons_available": all_seasons,
            "n_forecasts": 0,
        }

    placeholders = ",".join("?" for _ in target_seasons)
    eval_matches = db.fetchall(
        f"""
        SELECT * FROM matches
        WHERE league_code = ? AND status = 'finished' AND season IN ({placeholders})
        ORDER BY kickoff_at ASC, match_id ASC
        """,
        (league_code, *target_seasons),
    )

    sport_cfg = cfg.sport(league["sport_family"])
    plugin = get_plugin(league["model_plugin"])
    news_cutoff_min = int(league["news_cutoff_min"])
    max_age_min = int(league["max_snapshot_age_min"])
    buffer_min = int(sport_cfg["match_duration_buffer_min"])
    min_mult = float(cfg.team_news["min_multiplier"])
    max_mult = float(cfg.team_news["max_multiplier"])

    batches = _group_refit_batches(eval_matches, league["refit_mode"], int(league.get("refit_step") or 1))
    first_ko = ensure_utc(eval_matches[0]["kickoff_at"])
    assert first_ko is not None
    run_seed = deterministic_seed(run_kind, cfg.config_hash, league_code, ",".join(target_seasons))
    run_id = deterministic_run_id(
        run_kind,
        league_code,
        plugin.name,
        plugin.version,
        cfg.config_hash,
        first_ko,
        seed=run_seed,
        use_team_news=use_team_news,
        tag=tag or ",".join(target_seasons),
    )

    generated_rows: list[dict[str, Any]] = []
    now = utcnow()
    last_params: dict[str, Any] = {}
    last_n_train = 0

    for batch in batches:
        batch_first_ko = ensure_utc(batch[0]["kickoff_at"])
        assert batch_first_ko is not None
        batch_as_of = batch_first_ko - timedelta(minutes=news_cutoff_min)
        training = get_finished_matches_as_of(
            db,
            league_code=league_code,
            as_of_cutoff=batch_as_of,
            match_duration_buffer_min=buffer_min,
        )
        fitted = plugin.fit(training, as_of_cutoff=batch_as_of, sport_config=sport_cfg)
        last_params = fitted.params
        last_n_train = len(training)

        for m in batch:
            ko = ensure_utc(m["kickoff_at"])
            assert ko is not None
            news_cutoff_at = ko - timedelta(minutes=news_cutoff_min)
            as_of_cutoff = min(batch_as_of, news_cutoff_at)
            news_events = get_team_news_as_of(db, match_id=m["match_id"], as_of_cutoff=as_of_cutoff)
            home_adj = compute_team_news_adjustment(
                news_events,
                team_id=m["home_team_id"],
                min_mult=min_mult,
                max_mult=max_mult,
                enabled=use_team_news,
            )
            away_adj = compute_team_news_adjustment(
                news_events,
                team_id=m["away_team_id"],
                min_mult=min_mult,
                max_mult=max_mult,
                enabled=use_team_news,
            )
            # Only pre-match snapshots; NEVER closing odds
            odds_map = get_odds_snapshots_as_of(
                db,
                match_id=m["match_id"],
                as_of_cutoff=news_cutoff_at,
                snapshot_kinds=("forecast_time", "poll", "opening"),
                max_snapshot_age_min=max_age_min,
            )
            match_seed = deterministic_seed(cfg.config_hash, m["match_id"], news_cutoff_at.isoformat())
            preds, _drivers = plugin.predict_match(
                fitted,
                match=m,
                sport_config=sport_cfg,
                home_news=home_adj,
                away_news=away_adj,
                seed=match_seed,
            )
            for p in preds:
                lv = None if p.line_value is None else round(float(p.line_value), 2)
                snap = odds_map.get((p.market, p.selection, lv))
                if snap is not None:
                    o_val = float(snap["decimal_odds"])
                    o_ts = snap["captured_at"]
                    o_src = f"{snap['source_name']}:{snap['bookmaker']}"
                    p_status = snap["price_status"]
                else:
                    o_val = None
                    o_ts = None
                    o_src = None
                    p_status = "missing_at_forecast"
                fid = deterministic_forecast_id(run_id, m["match_id"], p.market, p.selection, lv)
                generated_rows.append(
                    {
                        "forecast_id": fid,
                        "run_id": run_id,
                        "run_kind": run_kind,
                        "kickoff_at": ko.isoformat().replace("+00:00", "Z"),
                        "as_of_cutoff": as_of_cutoff.isoformat().replace("+00:00", "Z"),
                        "news_cutoff_at": news_cutoff_at.isoformat().replace("+00:00", "Z"),
                        "model_version": plugin.version,
                        "config_hash": cfg.config_hash,
                        "league_code": league_code,
                        "match_id": m["match_id"],
                        "market": p.market,
                        "selection": p.selection,
                        "line_value": lv,
                        "probability": round(float(p.probability), 8),
                        "prob_win": None if p.prob_win is None else round(float(p.prob_win), 8),
                        "prob_half_win": None if p.prob_half_win is None else round(float(p.prob_half_win), 8),
                        "prob_push": None if p.prob_push is None else round(float(p.prob_push), 8),
                        "prob_half_loss": None if p.prob_half_loss is None else round(float(p.prob_half_loss), 8),
                        "prob_loss": None if p.prob_loss is None else round(float(p.prob_loss), 8),
                        "expected_return": None if p.expected_return is None else round(float(p.expected_return), 8),
                        "joint_method": p.joint_method,
                        "odds_at_forecast": o_val,
                        "odds_timestamp": o_ts,
                        "odds_source": o_src,
                        "price_status": p_status,
                        "drivers": p.drivers,
                    }
                )

    canonical_bytes = json.dumps(
        generated_rows,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=_canonical_json_default,
    ).encode("utf-8")
    output_digest = hashlib.sha256(canonical_bytes).hexdigest()

    inserted = 0
    forecasts_with_odds = sum(row["odds_at_forecast"] is not None for row in generated_rows)
    if persist:
        with db.connect() as conn:
            _insert_model_run(
                db,
                run_id=run_id,
                run_kind=run_kind,
                league_code=league_code,
                model_plugin=plugin.name,
                model_version=plugin.version,
                config_hash=cfg.config_hash,
                seed=run_seed,
                train_start=None,
                train_end=first_ko,
                as_of_cutoff=first_ko,
                use_team_news=use_team_news,
                n_training_matches=last_n_train,
                params=last_params,
                conn=conn,
            )
            for row in generated_rows:
                exists = db.fetchone(
                    "SELECT forecast_id FROM backtest_forecasts WHERE forecast_id = ?",
                    (row["forecast_id"],),
                    conn=conn,
                )
                if exists is not None:
                    continue
                db.execute(
                    """
                    INSERT INTO backtest_forecasts (
                      forecast_id, run_id, run_kind, generated_at, kickoff_at, as_of_cutoff,
                      news_cutoff_at, model_version, config_hash, league_code, match_id,
                      market, selection, line_value, probability,
                      prob_win, prob_half_win, prob_push, prob_half_loss, prob_loss,
                      expected_return, joint_method,
                      odds_at_forecast, odds_timestamp, odds_source, price_status, drivers_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["forecast_id"],
                        row["run_id"],
                        row["run_kind"],
                        now,
                        row["kickoff_at"],
                        row["as_of_cutoff"],
                        row["news_cutoff_at"],
                        row["model_version"],
                        row["config_hash"],
                        row["league_code"],
                        row["match_id"],
                        row["market"],
                        row["selection"],
                        row["line_value"],
                        row["probability"],
                        row["prob_win"],
                        row["prob_half_win"],
                        row["prob_push"],
                        row["prob_half_loss"],
                        row["prob_loss"],
                        row["expected_return"],
                        row["joint_method"],
                        row["odds_at_forecast"],
                        row["odds_timestamp"],
                        row["odds_source"],
                        row["price_status"],
                        json.dumps(row["drivers"], sort_keys=True),
                    ),
                    conn=conn,
                )
                inserted += 1

        score_res = score_forecasts(db, cfg, table="backtest_forecasts", run_id=run_id, league_code=league_code)
        cal = compute_calibration_summary(db, cfg, table="backtest_forecasts", run_id=run_id, league_code=league_code)
        if run_kind == "holdout":
            log_audit_event(
                db,
                actor=actor,
                action="holdout_eval",
                league_code=league_code,
                old_hash=None,
                new_hash=cfg.config_hash,
                details={
                    "run_id": run_id,
                    "override_used": allow_holdout_override,
                    "seasons": target_seasons,
                    "output_sha256": output_digest,
                    "n_matches": len(eval_matches),
                    "n_forecasts": len(generated_rows),
                    "mean_brier": cal["mean_brier"],
                    "mean_log_loss": cal["mean_log_loss"],
                    "mean_rps_1x2": cal["mean_rps_1x2"],
                },
            )
    else:
        score_res = None
        cal = None

    return {
        "run_id": run_id,
        "run_kind": run_kind,
        "league_code": league_code,
        "warmup_seasons": wu_seasons,
        "target_seasons": target_seasons,
        "n_matches": len(eval_matches),
        "n_batches": len(batches),
        "n_forecasts": len(generated_rows),
        "n_forecasts_with_odds": forecasts_with_odds,
        "forecast_odds_coverage": forecasts_with_odds / len(generated_rows) if generated_rows else 0.0,
        "forecasts_inserted": inserted,
        "output_sha256": output_digest,
        "scoring": score_res,
        "calibration": cal,
    }


def run_backtest(
    db: Database,
    cfg: AppConfig,
    *,
    league_code: str,
    run_kind: str = "backtest",
    use_team_news: bool = False,
    allow_holdout_override: bool = False,
    actor: str = "system",
    persist: bool = True,
    tag: str = "",
) -> dict[str, Any]:
    if run_kind != "holdout" or not persist:
        return _run_backtest_impl(
            db,
            cfg,
            league_code=league_code,
            run_kind=run_kind,
            use_team_news=use_team_news,
            allow_holdout_override=allow_holdout_override,
            actor=actor,
            persist=persist,
            tag=tag,
        )

    if db.fetchone("SELECT league_code FROM league_registry WHERE league_code = ?", (league_code,)) is None:
        raise KeyError(f"League not found: {league_code}")
    claim_id = claim_holdout_run(
        db,
        league_code=league_code,
        config_hash=cfg.config_hash,
        actor=actor,
    )
    try:
        return _run_backtest_impl(
            db,
            cfg,
            league_code=league_code,
            run_kind=run_kind,
            use_team_news=use_team_news,
            allow_holdout_override=allow_holdout_override,
            actor=actor,
            persist=persist,
            tag=tag,
        )
    finally:
        release_holdout_run(db, claim_id=claim_id)

"""Append-only live pre-match forecast logger."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta
from typing import Any

from ..as_of import (
    compute_team_news_adjustment,
    get_finished_matches_as_of,
    get_odds_snapshots_as_of,
    get_team_news_as_of,
)
from ..config import AppConfig
from ..db import Database
from ..ids import (
    deterministic_forecast_id,
    deterministic_run_id,
    deterministic_seed,
    ensure_utc,
    utcnow,
)
from ..models.registry import get_plugin


def _insert_model_run(
    db: Database,
    *,
    run_id: str,
    run_kind: str,
    league_code: str,
    model_plugin: str,
    model_version: str,
    config_hash: str,
    seed: int,
    train_start: datetime | None,
    train_end: datetime | None,
    as_of_cutoff: datetime,
    use_team_news: bool,
    n_training_matches: int,
    params: dict[str, Any],
    conn: Any | None = None,
) -> None:
    existing = db.fetchone("SELECT run_id FROM model_runs WHERE run_id = ?", (run_id,), conn=conn)
    if existing is not None:
        return
    db.execute(
        """
        INSERT INTO model_runs (
          run_id, run_kind, league_code, model_plugin, model_version, config_hash,
          git_sha, seed, train_start, train_end, as_of_cutoff,
          use_team_news, n_training_matches, params_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_id,
            run_kind,
            league_code,
            model_plugin,
            model_version,
            config_hash,
            os.getenv("GIT_SHA", "local"),
            seed,
            train_start,
            train_end,
            as_of_cutoff,
            use_team_news,
            n_training_matches,
            json.dumps(params, sort_keys=True),
            utcnow(),
        ),
        conn=conn,
    )


def run_live_forecasts(
    db: Database,
    cfg: AppConfig,
    *,
    league_code: str,
    now_override: datetime | None = None,
    match_ids: list[str] | None = None,
    use_team_news: bool | None = None,
) -> dict[str, Any]:
    """Fit on data strictly before now and append pre-match forecasts to `forecasts`."""
    now = ensure_utc(now_override) or utcnow()
    league = db.fetchone("SELECT * FROM league_registry WHERE league_code = ?", (league_code,))
    if league is None:
        raise KeyError(f"League not found: {league_code}")
    if not bool(league["enabled"]):
        return {
            "league_code": league_code,
            "status": "skipped_disabled",
            "forecasts_inserted": 0,
            "matches_forecasted": 0,
        }

    sport_family = league["sport_family"]
    sport_cfg = cfg.sport(sport_family)
    plugin = get_plugin(league["model_plugin"])
    news_enabled = bool(cfg.team_news["use_team_news_adjustments"]) if use_team_news is None else bool(use_team_news)
    min_mult = float(cfg.team_news["min_multiplier"])
    max_mult = float(cfg.team_news["max_multiplier"])
    news_cutoff_min = int(league["news_cutoff_min"])
    max_age_min = int(league["max_snapshot_age_min"])
    buffer_min = int(sport_cfg["match_duration_buffer_min"])

    # Fetch upcoming scheduled matches where generated_at < kickoff_at
    if match_ids:
        placeholders = ",".join("?" for _ in match_ids)
        upcoming = db.fetchall(
            f"""
            SELECT * FROM matches
            WHERE league_code = ? AND status = 'scheduled' AND kickoff_at > ?
              AND match_id IN ({placeholders})
            ORDER BY kickoff_at ASC, match_id ASC
            """,
            (league_code, now, *match_ids),
        )
    else:
        upcoming = db.fetchall(
            """
            SELECT * FROM matches
            WHERE league_code = ? AND status = 'scheduled' AND kickoff_at > ?
            ORDER BY kickoff_at ASC, match_id ASC
            """,
            (league_code, now),
        )

    if not upcoming:
        return {
            "league_code": league_code,
            "status": "no_upcoming_matches",
            "forecasts_inserted": 0,
            "matches_forecasted": 0,
        }

    training = get_finished_matches_as_of(
        db,
        league_code=league_code,
        as_of_cutoff=now,
        match_duration_buffer_min=buffer_min,
    )
    fitted = plugin.fit(training, as_of_cutoff=now, sport_config=sport_cfg)
    train_start = ensure_utc(training[0]["kickoff_at"]) if training else None
    train_end = ensure_utc(training[-1]["kickoff_at"]) if training else None
    run_seed = deterministic_seed("live", cfg.config_hash, league_code, now.isoformat())
    run_id = deterministic_run_id(
        "live",
        league_code,
        plugin.name,
        plugin.version,
        cfg.config_hash,
        now,
        seed=run_seed,
        use_team_news=news_enabled,
    )

    forecasts_inserted = 0
    matches_forecasted = 0
    skipped_missing_team_data = 0

    with db.connect() as conn:
        _insert_model_run(
            db,
            run_id=run_id,
            run_kind="live",
            league_code=league_code,
            model_plugin=plugin.name,
            model_version=plugin.version,
            config_hash=cfg.config_hash,
            seed=run_seed,
            train_start=train_start,
            train_end=train_end,
            as_of_cutoff=now,
            use_team_news=news_enabled,
            n_training_matches=len(training),
            params=fitted.params,
            conn=conn,
        )

        for m in upcoming:
            ko = ensure_utc(m["kickoff_at"])
            assert ko is not None
            news_cutoff_at = ko - timedelta(minutes=news_cutoff_min)
            # Strict point-in-time data cutoff: never read info after news_cutoff_at
            as_of_cutoff = min(now, news_cutoff_at)
            # Guarantee generated_at < kickoff_at (already filtered by SQL)
            if now >= ko:
                continue

            news_events = get_team_news_as_of(db, match_id=m["match_id"], as_of_cutoff=as_of_cutoff)
            home_adj = compute_team_news_adjustment(
                news_events,
                team_id=m["home_team_id"],
                min_mult=min_mult,
                max_mult=max_mult,
                enabled=news_enabled,
            )
            away_adj = compute_team_news_adjustment(
                news_events,
                team_id=m["away_team_id"],
                min_mult=min_mult,
                max_mult=max_mult,
                enabled=news_enabled,
            )

            odds_map = get_odds_snapshots_as_of(
                db,
                match_id=m["match_id"],
                as_of_cutoff=as_of_cutoff,
                snapshot_kinds=("forecast_time", "poll", "opening"),
                max_snapshot_age_min=max_age_min,
            )
            # Ensure we also derive predictions on any live bookmaker line present
            ref_lines: dict[str, list[float]] = {}
            for (omkt, _osel, olv) in odds_map:
                if olv is not None:
                    ref_lines.setdefault(omkt, []).append(float(olv))

            match_seed = deterministic_seed(cfg.config_hash, m["match_id"], as_of_cutoff.isoformat())
            preds, _drivers = plugin.predict_match(
                fitted,
                match=m,
                sport_config=sport_cfg,
                home_news=home_adj,
                away_news=away_adj,
                seed=match_seed,
                reference_lines=ref_lines,
            )
            matches_forecasted += 1

            for p in preds:
                lv = None if p.line_value is None else round(float(p.line_value), 2)
                snap = odds_map.get((p.market, p.selection, lv))
                if snap is not None:
                    o_val = float(snap["decimal_odds"])
                    o_ts = ensure_utc(snap["captured_at"])
                    o_src = f"{snap['source_name']}:{snap['bookmaker']}"
                    p_status = snap["price_status"]
                else:
                    # Never substitute closing odds
                    o_val = None
                    o_ts = None
                    o_src = None
                    p_status = "missing_at_forecast"

                fid = deterministic_forecast_id(run_id, m["match_id"], p.market, p.selection, lv)
                exists = db.fetchone("SELECT forecast_id FROM forecasts WHERE forecast_id = ?", (fid,), conn=conn)
                if exists is not None:
                    continue
                db.execute(
                    """
                    INSERT INTO forecasts (
                      forecast_id, run_id, generated_at, kickoff_at, as_of_cutoff,
                      news_cutoff_at, model_version, config_hash, league_code, match_id,
                      market, selection, line_value, probability,
                      prob_win, prob_half_win, prob_push, prob_half_loss, prob_loss,
                      expected_return, joint_method,
                      odds_at_forecast, odds_timestamp, odds_source, price_status, drivers_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fid,
                        run_id,
                        now,
                        ko,
                        as_of_cutoff,
                        news_cutoff_at,
                        plugin.version,
                        cfg.config_hash,
                        league_code,
                        m["match_id"],
                        p.market,
                        p.selection,
                        lv,
                        round(float(p.probability), 8),
                        None if p.prob_win is None else round(float(p.prob_win), 8),
                        None if p.prob_half_win is None else round(float(p.prob_half_win), 8),
                        None if p.prob_push is None else round(float(p.prob_push), 8),
                        None if p.prob_half_loss is None else round(float(p.prob_half_loss), 8),
                        None if p.prob_loss is None else round(float(p.prob_loss), 8),
                        None if p.expected_return is None else round(float(p.expected_return), 8),
                        p.joint_method,
                        o_val,
                        o_ts,
                        o_src,
                        p_status,
                        json.dumps(p.drivers, sort_keys=True),
                    ),
                    conn=conn,
                )
                forecasts_inserted += 1

    return {
        "run_id": run_id,
        "league_code": league_code,
        "status": "ok",
        "n_training_matches": len(training),
        "matches_forecasted": matches_forecasted,
        "forecasts_inserted": forecasts_inserted,
        "skipped_missing_team_data": skipped_missing_team_data,
    }

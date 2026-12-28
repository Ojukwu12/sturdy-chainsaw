"""Read-only holdout readiness assessment and forecast dry-run."""

from __future__ import annotations

from typing import Any

from ..audit import has_holdout_been_evaluated
from ..config import AppConfig
from ..db import Database
from ..ids import format_iso, utcnow
from .backtest_runner import _partition_seasons, get_season_readiness, run_backtest


def check_holdout_readiness(
    db: Database,
    cfg: AppConfig,
    *,
    league_code: str,
    allow_already_evaluated: bool = False,
) -> dict[str, Any]:
    league = db.fetchone(
        "SELECT league_code, name, sport_family FROM league_registry WHERE league_code = ?",
        (league_code,),
    )
    if league is None:
        raise KeyError(f"League not found: {league_code}")

    report: dict[str, Any] = {
        "league_code": league_code,
        "league_name": league["name"],
        "sport_family": league["sport_family"],
        "config_hash": cfg.config_hash,
        "checked_at": format_iso(utcnow()),
        "status": "blocked",
        "can_run": False,
        "blockers": [],
        "warnings": [],
        "season_readiness": [],
        "target_seasons": [],
        "n_matches": 0,
        "n_forecasts": 0,
        "n_forecasts_with_odds": 0,
        "forecast_odds_coverage": 0.0,
        "preflight_sha256": None,
    }

    already_evaluated = has_holdout_been_evaluated(
        db,
        league_code=league_code,
        config_hash=cfg.config_hash,
    )
    if already_evaluated and not allow_already_evaluated:
        report["status"] = "already_evaluated"
        report["blockers"].append(
            "A holdout has already been evaluated for this league and configuration hash."
        )
        return report
    if already_evaluated:
        report["warnings"].append(
            "An existing holdout audit was found; this readiness check is for an explicit override."
        )
    active_claim = db.fetchone(
        """
        SELECT started_at FROM holdout_run_locks
        WHERE league_code = ? AND config_hash = ?
        """,
        (league_code, cfg.config_hash),
    )
    if active_claim is not None:
        report["status"] = "in_progress"
        report["blockers"].append(
            f"A holdout is already running (claimed at {active_claim['started_at']})."
        )
        return report

    ratio = float(cfg.governance["holdout_min_completed_season_ratio"])
    seasons = get_season_readiness(
        db,
        league_code=league_code,
        minimum_match_ratio=ratio,
    )
    report["season_readiness"] = seasons
    completed = [row["season"] for row in seasons if row["complete"]]
    max_seasons = int(cfg.backtest["max_seasons"])
    warmup_seasons = int(cfg.backtest["warmup_seasons"])
    holdout_seasons = int(cfg.backtest["holdout_seasons"])
    minimum_seasons = max(warmup_seasons + holdout_seasons + 1, 4)
    selected = completed[-max_seasons:]
    if len(selected) < minimum_seasons:
        report["blockers"].append(
            f"Need at least {minimum_seasons} complete seasons for warmup, "
            f"walk-forward, and a holdout with a three-season completeness baseline; "
            f"found {len(selected)}."
        )
        return report

    _warmup, walk_forward, target = _partition_seasons(
        selected,
        max_seasons,
        warmup_seasons,
        holdout_seasons,
    )
    if not walk_forward or not target:
        report["blockers"].append(
            "The configured season split does not include both walk-forward and holdout seasons."
        )
        return report
    report["target_seasons"] = target

    target_row = next((row for row in seasons if row["season"] == target[-1]), None)
    if target_row is None or not target_row["complete"]:
        report["blockers"].append("The selected holdout season is not verified complete.")
        return report

    report["n_matches"] = target_row["finished_matches"]
    if report["n_matches"] <= 0:
        report["blockers"].append("The selected holdout season has no finished matches.")
        return report

    preflight = run_backtest(
        db,
        cfg,
        league_code=league_code,
        run_kind="holdout",
        allow_holdout_override=allow_already_evaluated,
        persist=False,
        actor="readiness-check",
    )
    report["n_matches"] = int(preflight.get("n_matches", 0))
    report["n_forecasts"] = int(preflight.get("n_forecasts", 0))
    report["n_forecasts_with_odds"] = int(preflight.get("n_forecasts_with_odds", 0))
    report["forecast_odds_coverage"] = float(preflight.get("forecast_odds_coverage", 0.0))
    report["preflight_sha256"] = preflight.get("output_sha256")
    if preflight.get("status") is not None:
        report["blockers"].append(f"Forecast preflight returned status: {preflight['status']}.")
    if report["n_matches"] <= 0 or report["n_forecasts"] <= 0:
        report["blockers"].append("The holdout dry-run did not produce any forecasts.")

    if report["forecast_odds_coverage"] < 1.0:
        report["warnings"].append(
            "Historical forecast-time odds are missing for some holdout forecasts; "
            "model probability scoring can run, but recommendation value/CLV is not fully assessed."
        )
    if not report["blockers"]:
        report["status"] = "ready"
        report["can_run"] = True
    return report

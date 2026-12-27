"""One-click orchestrator for UI/CLI actions with audit logging and quota previews."""

from __future__ import annotations

from typing import Any

from ..audit import log_audit_event
from ..config import AppConfig
from ..db import Database
from ..ingestion.balldontlie import fetch_and_ingest_games
from ..ingestion.football_data_co_uk import fetch_and_ingest_seasons, recent_completed_seasons
from ..ingestion.football_data_org import fetch_and_ingest_fixtures
from ..ingestion.the_odds_api import estimate_credit_cost, fetch_and_ingest_odds
from ..scoring.engine import score_forecasts
from .forecast_runner import run_live_forecasts


def _parse_ext_codes(league_row: dict[str, Any]) -> dict[str, Any]:
    import json

    raw = league_row.get("external_codes_json", {})
    if isinstance(raw, str):
        return json.loads(raw)
    return dict(raw or {})


def preview_odds_fetch(
    db: Database,
    cfg: AppConfig,
    *,
    league_code: str,
    regions: str | None = None,
    markets: str | None = None,
) -> dict[str, Any]:
    lg = db.fetchone("SELECT * FROM league_registry WHERE league_code = ?", (league_code,))
    if lg is None:
        raise KeyError(f"League not found: {league_code}")
    sport_family = lg["sport_family"]
    reg = regions or str(cfg.odds_api["default_regions"])
    mkt = markets or str(cfg.odds_api["default_markets"][sport_family])
    est = estimate_credit_cost(reg, mkt)
    last_quota = db.fetchone(
        "SELECT credits_remaining, recorded_at FROM api_quota_log WHERE provider = 'the_odds_api' ORDER BY quota_id DESC LIMIT 1"
    )
    remaining = last_quota["credits_remaining"] if last_quota else None
    ext = _parse_ext_codes(lg)
    return {
        "league_code": league_code,
        "sport_family": sport_family,
        "sport_key": ext.get("the_odds_api"),
        "regions": reg,
        "markets": mkt,
        "estimated_credits": est,
        "last_known_remaining": remaining,
        "budget": int(cfg.odds_api["monthly_credit_budget"]),
        "warning": (remaining is not None and (remaining - est) < int(cfg.odds_api["min_remaining_warning"])),
    }


def action_sync_fixtures(
    db: Database,
    cfg: AppConfig,
    *,
    league_code: str,
    actor: str = "operator",
) -> dict[str, Any]:
    lg = db.fetchone("SELECT * FROM league_registry WHERE league_code = ?", (league_code,))
    if lg is None:
        raise KeyError(f"League not found: {league_code}")
    ext = _parse_ext_codes(lg)
    if lg["sport_family"] == "football":
        comp = ext.get("football_data_org")
        if not comp:
            raise ValueError(f"No football_data_org code configured for {league_code}")
        res = fetch_and_ingest_fixtures(db, league_code=league_code, competition_code=comp)
    elif lg["sport_family"] == "basketball":
        if not ext.get("balldontlie"):
            raise ValueError(f"No balldontlie code configured for {league_code}; use CSV import.")
        res = fetch_and_ingest_games(db, league_code=league_code)
    else:
        raise ValueError(f"No fixture adapter configured for sport_family={lg['sport_family']}")
    log_audit_event(
        db,
        actor=actor,
        action="ingestion_run",
        league_code=league_code,
        details={"kind": "sync_fixtures", "result": res},
    )
    return res


def action_sync_history(
    db: Database,
    cfg: AppConfig,
    *,
    league_code: str,
    n_seasons: int | None = None,
    actor: str = "operator",
) -> dict[str, Any]:
    lg = db.fetchone("SELECT * FROM league_registry WHERE league_code = ?", (league_code,))
    if lg is None:
        raise KeyError(f"League not found: {league_code}")
    if lg["sport_family"] != "football":
        raise ValueError("Automated historical CSV download is currently configured for football; upload CSV for basketball.")
    ext = _parse_ext_codes(lg)
    div_code = ext.get("football_data_co_uk")
    if not div_code:
        raise ValueError(f"No football_data_co_uk code configured for {league_code}")
    cap = min(int(n_seasons or cfg.backtest["max_seasons"]), int(cfg.backtest["max_seasons"]))
    seasons = recent_completed_seasons(cap)
    res = fetch_and_ingest_seasons(db, league_code=league_code, fd_div_code=div_code, seasons=seasons)
    log_audit_event(
        db,
        actor=actor,
        action="ingestion_run",
        league_code=league_code,
        details={"kind": "sync_history", "seasons": seasons, "status": res["status"], "matches": res["matches_upserted"]},
    )
    return res


def action_fetch_odds(
    db: Database,
    cfg: AppConfig,
    *,
    league_code: str,
    regions: str | None = None,
    markets: str | None = None,
    snapshot_kind: str = "forecast_time",
    actor: str = "operator",
) -> dict[str, Any]:
    lg = db.fetchone("SELECT * FROM league_registry WHERE league_code = ?", (league_code,))
    if lg is None:
        raise KeyError(f"League not found: {league_code}")
    ext = _parse_ext_codes(lg)
    sport_key = ext.get("the_odds_api")
    if not sport_key:
        raise ValueError(f"No the_odds_api sport_key configured for {league_code}")
    reg = regions or str(cfg.odds_api["default_regions"])
    mkt = markets or str(cfg.odds_api["default_markets"][lg["sport_family"]])
    res = fetch_and_ingest_odds(
        db,
        league_code=league_code,
        sport_family=lg["sport_family"],
        sport_key=sport_key,
        regions=reg,
        markets=mkt,
        snapshot_kind=snapshot_kind,
    )
    log_audit_event(
        db,
        actor=actor,
        action="ingestion_run",
        league_code=league_code,
        details={"kind": "fetch_odds", "credits_used": res["credits_used"], "credits_remaining": res["credits_remaining"]},
    )
    return res


def action_run_pipeline(
    db: Database,
    cfg: AppConfig,
    *,
    league_code: str,
    actor: str = "operator",
) -> dict[str, Any]:
    """One-click live forecast + score finished matches for a league."""
    fc = run_live_forecasts(db, cfg, league_code=league_code)
    sc = score_forecasts(db, cfg, table="forecasts", league_code=league_code)
    log_audit_event(
        db,
        actor=actor,
        action="manual_action",
        league_code=league_code,
        details={"kind": "run_pipeline", "forecasts": fc, "scoring": sc},
    )
    return {"forecast": fc, "scoring": sc}

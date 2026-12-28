"""FastAPI application: read-only GET endpoints + token-protected POST action endpoints."""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ..audit import toggle_league
from ..config import AppConfig, load_config
from ..db import Database
from ..ids import ensure_utc
from ..ingestion.basketball_csv import ingest_basketball_csv_text
from ..ingestion.team_news import add_team_news_event
from ..scoring.engine import compute_calibration_summary, score_forecasts
from ..services.actions import (
    action_fetch_odds,
    action_run_pipeline,
    action_sync_fixtures,
    action_sync_history,
    preview_odds_fetch,
)
from ..services.backtest_runner import run_backtest
from ..services.forecast_runner import run_live_forecasts
from .auth import SESSION_COOKIE_NAME, require_auth, verify_token_value

STATIC_DIR = Path(__file__).resolve().parent / "static"


class LoginRequest(BaseModel):
    token: str


class ToggleLeagueRequest(BaseModel):
    enabled: bool
    reason: str = ""


class LeagueActionRequest(BaseModel):
    league_code: str


class HistorySyncRequest(BaseModel):
    league_code: str
    n_seasons: int | None = Field(default=None, ge=1, le=7)


class OddsFetchRequest(BaseModel):
    league_code: str
    regions: str | None = None
    markets: str | None = None
    snapshot_kind: str = "forecast_time"


class BacktestRequest(BaseModel):
    league_code: str
    run_kind: str = "backtest"
    use_team_news: bool = False
    allow_holdout_override: bool = False


class TeamNewsRequest(BaseModel):
    match_id: str
    team_id: str
    event_type: str
    effective_at: str
    attack_mult: float = Field(default=1.0, ge=0.5, le=1.5)
    defense_mult: float = Field(default=1.0, ge=0.5, le=1.5)
    pace_mult: float = Field(default=1.0, ge=0.7, le=1.3)
    notes: str = ""
    supersedes_event_id: int | None = None
    is_retracted: bool = False


class BasketballCsvRequest(BaseModel):
    league_code: str = "NBA"
    csv_text: str


def _parse_json_field(val: Any) -> Any:
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return val
    return val


def _recommendation_edge(row: dict[str, Any], odds: float) -> float | None:
    outcome_fields = ("prob_win", "prob_half_win", "prob_push", "prob_half_loss", "prob_loss")
    values = [row.get(field) for field in outcome_fields]
    if all(value is not None for value in values):
        probabilities = [float(value) for value in values if value is not None]
        if (
            all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in probabilities)
            and abs(sum(probabilities) - 1.0) <= 1e-4
        ):
            win, half_win, push, half_loss, loss = probabilities
            return sum(
                probability * payout
                for probability, payout in (
                    (win, odds - 1.0),
                    (half_win, (odds - 1.0) * 0.5),
                    (push, 0.0),
                    (half_loss, -0.5),
                    (loss, -1.0),
                )
            )

    probability = float(row["probability"])
    if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
        return None
    return probability * odds - 1.0


def _kelly_fraction(row: dict[str, Any], odds: float) -> float | None:
    if not math.isfinite(odds) or odds <= 1.0:
        return None

    outcome_fields = ("prob_win", "prob_half_win", "prob_push", "prob_half_loss", "prob_loss")
    values = [row.get(field) for field in outcome_fields]
    if all(value is not None for value in values):
        probabilities = [float(value) for value in values if value is not None]
        if (
            all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in probabilities)
            and abs(sum(probabilities) - 1.0) <= 1e-4
        ):
            win, half_win, push, half_loss, loss = probabilities
            outcomes = (
                (win, odds - 1.0),
                (half_win, (odds - 1.0) * 0.5),
                (push, 0.0),
                (half_loss, -0.5),
                (loss, -1.0),
            )
        else:
            outcomes = ()
    else:
        outcomes = ()

    if not outcomes:
        probability = float(row["probability"])
        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            return None
        outcomes = ((probability, odds - 1.0), (1.0 - probability, -1.0))

    def derivative(fraction: float) -> float:
        return sum(
            probability * payout / (1.0 + fraction * payout)
            for probability, payout in outcomes
            if probability > 0.0
        )

    if derivative(0.0) <= 0.0:
        return 0.0

    low, high = 0.0, 1.0 - 1e-12
    for _ in range(80):
        fraction = (low + high) / 2.0
        if derivative(fraction) > 0.0:
            low = fraction
        else:
            high = fraction
    return (low + high) / 2.0


def _recommendation_rank_key(item: dict[str, Any]) -> tuple[bool, float, float, str]:
    rank_score = item.get("_rank_score")
    return (
        rank_score is None,
        -(float(rank_score) if rank_score is not None else 0.0),
        -float(item["probability"]),
        str(item["kickoff_at"]),
    )


def _recommendation_confidence_key(item: dict[str, Any]) -> tuple[float, str, str, str]:
    return (
        -float(item["probability"]),
        str(item.get("kickoff_at") or item.get("match_kickoff") or ""),
        str(item["match_id"]),
        str(item["selection"]),
    )


def _build_recommendations(
    rows: list[dict[str, Any]],
    recommendations_cfg: dict[str, Any],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    top_picks_per_market = max(0, int(recommendations_cfg["top_picks_per_market"]))
    max_longshots_per_market = max(0, int(recommendations_cfg["max_longshots_per_market"]))
    longshot_max_probability = float(recommendations_cfg["longshot_max_probability"])
    longshot_min_odds = float(recommendations_cfg["longshot_min_odds"])
    longshot_min_edge = float(recommendations_cfg["longshot_min_edge"])

    candidates_by_market: dict[tuple[str, str], list[dict[str, Any]]] = {}
    longshots_by_market: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for row in rows:
        odds = row.get("odds_at_forecast")
        candidate = dict(row)
        candidate["edge"] = _recommendation_edge(row, float(odds)) if odds is not None else None
        candidate["_rank_score"] = _kelly_fraction(row, float(odds)) if odds is not None else None
        candidate["drivers_json"] = _parse_json_field(candidate.get("drivers_json"))

        market_key = (str(row["league_code"]), str(row["market"]))
        candidates_by_market.setdefault(market_key, []).append(candidate)

        probability = float(row["probability"])
        if (
            odds is None
            or probability > longshot_max_probability
            or float(odds) < longshot_min_odds
        ):
            continue
        edge = _recommendation_edge(row, float(odds))
        if edge is None or edge < longshot_min_edge:
            continue
        longshot = dict(candidate)
        longshot["recommendation_type"] = "longshot"
        longshots_by_market.setdefault(market_key, {})[str(row["forecast_id"])] = longshot

    recommendations: list[dict[str, Any]] = []
    market_keys = sorted(set(candidates_by_market) | set(longshots_by_market))
    for market_key in market_keys:
        top_picks = sorted(
            candidates_by_market.get(market_key, []),
            key=_recommendation_confidence_key,
        )[:top_picks_per_market]
        longshots = sorted(
            longshots_by_market.get(market_key, {}).values(),
            key=_recommendation_rank_key,
        )[:max_longshots_per_market]
        longshot_ids = {str(item["forecast_id"]) for item in longshots}

        for item in top_picks:
            if str(item["forecast_id"]) not in longshot_ids:
                item["recommendation_type"] = "model_pick"
                recommendations.append(item)
        recommendations.extend(longshots)

    for item in recommendations:
        item.pop("_rank_score", None)
    return recommendations[:limit]


def create_app(db: Database | None = None, cfg: AppConfig | None = None) -> FastAPI:
    app = FastAPI(title="Multi-Sport Pre-Match Predictor", version="0.2.0")
    app_cfg = cfg or load_config()
    app_db = db or Database()
    app.state.cfg = app_cfg
    app.state.db = app_db

    def get_db() -> Database:
        return app.state.db

    def get_cfg() -> AppConfig:
        return app.state.cfg

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "version": app.version,
            "config_hash": get_cfg().config_hash,
            "db_dialect": get_db().dialect,
        }

    @app.get("/")
    def index():
        idx = STATIC_DIR / "index.html"
        if idx.exists():
            return FileResponse(idx)
        return JSONResponse({"service": "multi-sport-predictor", "status": "ok"})

    @app.get("/how-it-works")
    def how_it_works():
        idx = STATIC_DIR / "index.html"
        if idx.exists():
            return FileResponse(idx)
        return JSONResponse({"service": "multi-sport-predictor", "status": "ok"})

    @app.post("/api/auth/login")
    def login(body: LoginRequest, response: Response) -> dict[str, Any]:
        if not verify_token_value(body.token):
            raise HTTPException(status_code=401, detail="Invalid access token")
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=body.token.strip(),
            httponly=True,
            samesite="lax",
            secure=False,  # Works both locally and behind Vercel HTTPS terminator
            max_age=60 * 60 * 24 * 14,
        )
        return {"authenticated": True}

    @app.post("/api/auth/logout")
    def logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(SESSION_COOKIE_NAME)
        return {"authenticated": False}

    # --- READ-ONLY GET ENDPOINTS ---

    @app.get("/api/overview")
    def overview(
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        leagues = database.fetchall("SELECT * FROM league_registry ORDER BY sport_family, league_code")
        for lg in leagues:
            lg["enabled"] = bool(lg["enabled"])
            lg["external_codes_json"] = _parse_json_field(lg.get("external_codes_json"))
        match_counts = database.fetchone("SELECT COUNT(*) AS n FROM matches") or {"n": 0}
        fc_counts = database.fetchone("SELECT COUNT(*) AS n FROM forecasts") or {"n": 0}
        bt_counts = database.fetchone("SELECT COUNT(*) AS n FROM backtest_forecasts") or {"n": 0}
        sc_counts = database.fetchone("SELECT COUNT(*) AS n FROM forecast_scores") or {"n": 0}
        last_quota = database.fetchone(
            "SELECT * FROM api_quota_log WHERE provider = 'the_odds_api' ORDER BY quota_id DESC LIMIT 1"
        )
        return {
            "config_hash": config.config_hash,
            "db_dialect": database.dialect,
            "leagues": leagues,
            "counts": {
                "matches": int(match_counts["n"]),
                "live_forecasts": int(fc_counts["n"]),
                "backtest_forecasts": int(bt_counts["n"]),
                "scored_live": int(sc_counts["n"]),
            },
            "quota": {
                "budget": int(config.odds_api["monthly_credit_budget"]),
                "credits_remaining": last_quota["credits_remaining"] if last_quota else None,
                "last_used": last_quota["credits_used"] if last_quota else None,
                "recorded_at": last_quota["recorded_at"] if last_quota else None,
            },
        }

    @app.get("/api/leagues")
    def list_leagues(
        sport_family: str | None = None,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> list[dict[str, Any]]:
        if sport_family:
            rows = database.fetchall(
                "SELECT * FROM league_registry WHERE sport_family = ? ORDER BY league_code",
                (sport_family,),
            )
        else:
            rows = database.fetchall("SELECT * FROM league_registry ORDER BY sport_family, league_code")
        for r in rows:
            r["enabled"] = bool(r["enabled"])
            r["external_codes_json"] = _parse_json_field(r.get("external_codes_json"))
        return rows

    @app.get("/api/matches")
    def list_matches(
        league_code: str | None = None,
        sport_family: str | None = None,
        status: str | None = None,
        limit: int = Query(default=60, ge=1, le=300),
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> list[dict[str, Any]]:
        where = ["1=1"]
        params: list[Any] = []
        if league_code:
            where.append("m.league_code = ?")
            params.append(league_code)
        if sport_family:
            where.append("lr.sport_family = ?")
            params.append(sport_family)
        if status:
            where.append("m.status = ?")
            params.append(status)
        params.append(limit)
        rows = database.fetchall(
            f"""
            SELECT m.*, lr.sport_family, lr.name AS league_name,
                   ht.name AS home_team_name, at.name AS away_team_name
            FROM matches m
            JOIN league_registry lr ON lr.league_code = m.league_code
            JOIN teams ht ON ht.team_id = m.home_team_id
            JOIN teams at ON at.team_id = m.away_team_id
            WHERE {' AND '.join(where)}
            ORDER BY m.kickoff_at DESC
            LIMIT ?
            """,
            params,
        )
        return rows

    @app.get("/api/forecasts")
    def list_forecasts(
        league_code: str | None = None,
        match_id: str | None = None,
        market: str | None = None,
        kickoff_date: date | None = None,
        latest_only: bool = False,
        source_table: str = Query(default="forecasts", pattern="^(forecasts|backtest_forecasts)$"),
        limit: int = Query(default=150, ge=1, le=1000),
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> list[dict[str, Any]]:
        where = ["1=1"]
        params: list[Any] = []
        if latest_only:
            if league_code:
                where.append(
                    "f.run_id = (SELECT run_id FROM "
                    f"{source_table} lf "
                    "WHERE lf.league_code = ? "
                    "ORDER BY lf.generated_at DESC LIMIT 1)"
                )
                params.append(league_code)
            else:
                where.append(
                    "f.run_id IN ("
                    "SELECT lf.run_id FROM "
                    f"{source_table} lf "
                    "JOIN (SELECT league_code, MAX(generated_at) AS generated_at "
                    f"FROM {source_table} GROUP BY league_code) latest "
                    "ON latest.league_code = lf.league_code "
                    "AND latest.generated_at = lf.generated_at)"
                )
        if league_code:
            where.append("f.league_code = ?")
            params.append(league_code)
        if match_id:
            where.append("f.match_id = ?")
            params.append(match_id)
        if market:
            where.append("f.market = ?")
            params.append(market)
        if kickoff_date:
            day_start = datetime.combine(kickoff_date, datetime.min.time(), tzinfo=timezone.utc)
            day_end = day_start + timedelta(days=1)
            where.append("f.kickoff_at >= ? AND f.kickoff_at < ?")
            params.extend((day_start, day_end))
        params.append(limit)
        rows = database.fetchall(
            f"""
            SELECT f.*, ht.name AS home_team_name, at.name AS away_team_name, m.status AS match_status
            FROM {source_table} f
            JOIN matches m ON m.match_id = f.match_id
            JOIN teams ht ON ht.team_id = m.home_team_id
            JOIN teams at ON at.team_id = m.away_team_id
            WHERE {' AND '.join(where)}
            ORDER BY f.kickoff_at DESC, f.market ASC, f.selection ASC
            LIMIT ?
            """,
            params,
        )
        for r in rows:
            r["drivers_json"] = _parse_json_field(r.get("drivers_json"))
        return rows

    @app.get("/api/recommendations")
    def get_recommendations(
        league_code: str | None = None,
        limit: int = Query(default=200, ge=1, le=200),
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> list[dict[str, Any]]:
        where = ["f.league_code = lr.league_code", "m.status = 'scheduled'", "m.kickoff_at > f.generated_at"]
        params: list[Any] = []
        if league_code:
            where.append("f.league_code = ?")
            params.append(league_code)

        rows = database.fetchall(
            f"""
            SELECT f.*, ht.name AS home_team_name, at.name AS away_team_name,
                   m.kickoff_at AS match_kickoff, lr.sport_family
            FROM forecasts f
            JOIN matches m ON m.match_id = f.match_id
            JOIN league_registry lr ON lr.league_code = f.league_code
            JOIN teams ht ON ht.team_id = m.home_team_id
            JOIN teams at ON at.team_id = m.away_team_id
            WHERE {' AND '.join(where)}
              AND f.run_id IN (
                SELECT lf.run_id
                FROM forecasts lf
                JOIN (
                  SELECT league_code, MAX(generated_at) AS generated_at
                  FROM forecasts
                  GROUP BY league_code
                ) latest
                  ON latest.league_code = lf.league_code
                 AND latest.generated_at = lf.generated_at
              )
            ORDER BY m.kickoff_at ASC, f.probability DESC
            """,
            params,
        )

        return _build_recommendations(
            rows,
            config.raw["recommendations"],
            limit=limit,
        )

    @app.get("/api/calibration")
    def get_calibration(
        source_table: str = Query(default="forecasts", pattern="^(forecasts|backtest_forecasts)$"),
        league_code: str | None = None,
        market: str | None = None,
        run_id: str | None = None,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        return compute_calibration_summary(
            database,
            config,
            table=source_table,
            league_code=league_code,
            market=market,
            run_id=run_id,
        )

    @app.get("/api/audit")
    def get_audit_log(
        limit: int = Query(default=100, ge=1, le=500),
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> dict[str, Any]:
        audits = database.fetchall("SELECT * FROM audit_log ORDER BY audit_id DESC LIMIT ?", (limit,))
        for a in audits:
            a["details_json"] = _parse_json_field(a.get("details_json"))
        ingestions = database.fetchall("SELECT * FROM ingestion_runs ORDER BY started_at DESC LIMIT ?", (limit,))
        for i in ingestions:
            i["details_json"] = _parse_json_field(i.get("details_json"))
        quotas = database.fetchall("SELECT * FROM api_quota_log ORDER BY quota_id DESC LIMIT ?", (limit,))
        return {"audit_log": audits, "ingestion_runs": ingestions, "api_quota_log": quotas}

    @app.get("/api/odds/preview")
    def odds_preview(
        league_code: str,
        regions: str | None = None,
        markets: str | None = None,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        try:
            return preview_odds_fetch(database, config, league_code=league_code, regions=regions, markets=markets)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/team-news")
    def list_team_news(
        match_id: str | None = None,
        limit: int = Query(default=100, ge=1, le=300),
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> list[dict[str, Any]]:
        if match_id:
            rows = database.fetchall(
                "SELECT * FROM team_news_events WHERE match_id = ? ORDER BY entered_at DESC LIMIT ?",
                (match_id, limit),
            )
        else:
            rows = database.fetchall(
                "SELECT * FROM team_news_events ORDER BY entered_at DESC LIMIT ?",
                (limit,),
            )
        for r in rows:
            r["payload_json"] = _parse_json_field(r.get("payload_json"))
        return rows

    # --- AUTHENTICATED ONE-CLICK ACTION ENDPOINTS ---

    @app.post("/api/actions/leagues/{league_code}/toggle")
    def api_toggle_league(
        league_code: str,
        body: ToggleLeagueRequest,
        actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> dict[str, Any]:
        try:
            return toggle_league(database, league_code=league_code, enabled=body.enabled, actor=actor, reason=body.reason)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/actions/sync-fixtures")
    def api_sync_fixtures(
        body: LeagueActionRequest,
        actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        try:
            return action_sync_fixtures(database, config, league_code=body.league_code, actor=actor)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/actions/sync-history")
    def api_sync_history(
        body: HistorySyncRequest,
        actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        try:
            return action_sync_history(
                database, config, league_code=body.league_code, n_seasons=body.n_seasons, actor=actor
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/actions/fetch-odds")
    def api_fetch_odds(
        body: OddsFetchRequest,
        actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        try:
            return action_fetch_odds(
                database,
                config,
                league_code=body.league_code,
                regions=body.regions,
                markets=body.markets,
                snapshot_kind=body.snapshot_kind,
                actor=actor,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/actions/run-pipeline")
    def api_run_pipeline(
        body: LeagueActionRequest,
        actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        try:
            return action_run_pipeline(database, config, league_code=body.league_code, actor=actor)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/actions/score")
    def api_score(
        body: LeagueActionRequest,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        return score_forecasts(database, config, table="forecasts", league_code=body.league_code)

    @app.post("/api/actions/forecast")
    def api_forecast(
        body: LeagueActionRequest,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        try:
            return run_live_forecasts(database, config, league_code=body.league_code)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/actions/backtest")
    def api_backtest(
        body: BacktestRequest,
        actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        try:
            return run_backtest(
                database,
                config,
                league_code=body.league_code,
                run_kind=body.run_kind,
                use_team_news=body.use_team_news,
                allow_holdout_override=body.allow_holdout_override,
                actor=actor,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/actions/team-news")
    def api_add_team_news(
        body: TeamNewsRequest,
        actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> dict[str, Any]:
        try:
            eff = ensure_utc(body.effective_at)
            assert eff is not None
            return add_team_news_event(
                database,
                match_id=body.match_id,
                team_id=body.team_id,
                event_type=body.event_type,
                effective_at=eff,
                attack_mult=body.attack_mult,
                defense_mult=body.defense_mult,
                pace_mult=body.pace_mult,
                payload={"notes": body.notes} if body.notes else {},
                supersedes_event_id=body.supersedes_event_id,
                is_retracted=body.is_retracted,
                actor=actor,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/actions/import-basketball-csv")
    def api_import_bball_csv(
        body: BasketballCsvRequest,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> dict[str, Any]:
        try:
            return ingest_basketball_csv_text(database, league_code=body.league_code, csv_text=body.csv_text)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app


app = create_app()

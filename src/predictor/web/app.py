"""FastAPI application: read-only GET endpoints + token-protected POST action endpoints."""

from __future__ import annotations

import json
from datetime import datetime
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
        limit: int = Query(default=4, ge=1, le=20),
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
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

        best_by_match: dict[str, dict[str, Any]] = {}
        for row in rows:
            probability = float(row["probability"])
            odds = row.get("odds_at_forecast")
            edge = None
            if odds is not None:
                edge = probability * float(odds) - 1.0
            candidate = dict(row)
            candidate["edge"] = edge
            candidate["drivers_json"] = _parse_json_field(candidate.get("drivers_json"))

            current = best_by_match.get(row["match_id"])
            if current is None:
                best_by_match[row["match_id"]] = candidate
                continue
            candidate_score = (edge if edge is not None else probability - 0.5)
            current_score = (current["edge"] if current["edge"] is not None else current["probability"] - 0.5)
            if candidate_score > current_score:
                best_by_match[row["match_id"]] = candidate

        standard_picks = sorted(
            best_by_match.values(),
            key=lambda item: (
                -1 if item["edge"] is not None else 0,
                -(item["edge"] if item["edge"] is not None else float(item["probability"])),
                item["kickoff_at"],
            ),
        )
        longshots_by_id: dict[str, dict[str, Any]] = {}
        for row in rows:
            odds = row.get("odds_at_forecast")
            probability = float(row["probability"])
            if odds is None or probability > 0.20 or float(odds) < 5.0:
                continue
            edge = probability * float(odds) - 1.0
            if edge < 0.05:
                continue
            candidate = dict(row)
            candidate["edge"] = edge
            candidate["recommendation_type"] = "longshot"
            candidate["drivers_json"] = _parse_json_field(candidate.get("drivers_json"))
            longshots_by_id[str(candidate["forecast_id"])] = candidate
        longshots = sorted(
            longshots_by_id.values(),
            key=lambda item: (-float(item["edge"]), item["kickoff_at"]),
        )[:4]

        longshot_matches = {item["match_id"] for item in longshots}
        standard_picks = [
            item for item in standard_picks if item["match_id"] not in longshot_matches
        ]
        standard_picks = standard_picks[: max(0, limit - len(longshots))]
        for item in standard_picks:
            item["recommendation_type"] = "model_pick"
        return standard_picks + longshots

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

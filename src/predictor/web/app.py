"""FastAPI application: read-only GET endpoints + token-protected POST action endpoints."""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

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
from ..scoring.vig import remove_vig
from ..services.actions import (
    action_fetch_odds,
    action_run_pipeline,
    action_sync_fixtures,
    action_sync_history,
    preview_odds_fetch,
)
from ..services.backtest_runner import run_backtest
from ..services.forecast_runner import run_live_forecasts
from ..services.holdout_readiness import check_holdout_readiness
from ..services.player_props import forecast_player_markets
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


class PlayerProjectionRequest(BaseModel):
    person_id: str = Field(min_length=1, max_length=64)
    markets: list[
        Literal["points", "rebounds", "assists", "steals", "blocks", "minutes_played"]
    ] = Field(min_length=1, max_length=6)
    lines: dict[str, float] = Field(default_factory=dict)


def _parse_json_field(val: Any) -> Any:
    if isinstance(val, str):
        try:
            return json.loads(val)
        except Exception:
            return val
    return val


def _recommendation_edge(row: dict[str, Any], odds: float) -> float | None:
    market_probability = row.get("market_removed_probability")
    if market_probability is None:
        return None
    try:
        fair_probability = float(market_probability)
        probability = float(row["probability"])
    except (TypeError, ValueError):
        return None
    if (
        not math.isfinite(fair_probability)
        or not 0.0 <= fair_probability <= 1.0
        or not math.isfinite(probability)
        or not 0.0 <= probability <= 1.0
        or not math.isfinite(odds)
        or odds <= 1.0
    ):
        return None
    return probability - fair_probability


def _expected_return(row: dict[str, Any], odds: float) -> float | None:
    if not math.isfinite(odds) or odds <= 1.0:
        return None
    fields = ("prob_win", "prob_half_win", "prob_push", "prob_half_loss", "prob_loss")
    values = [row.get(field) for field in fields]
    if all(value is not None for value in values):
        probabilities = [float(value) for value in values if value is not None]
        if (
            all(math.isfinite(value) and 0.0 <= value <= 1.0 for value in probabilities)
            and abs(sum(probabilities) - 1.0) <= 1e-4
        ):
            win, half_win, push, half_loss, loss = probabilities
            return (
                win * (odds - 1.0)
                + half_win * (odds - 1.0) * 0.5
                - half_loss * 0.5
                - loss
            )
    try:
        probability = float(row["probability"])
    except (KeyError, TypeError, ValueError):
        return None
    if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
        return None
    return probability * odds - 1.0


def _model_view_clause(alias: str, model_view: str) -> tuple[str, tuple[str, ...]]:
    if model_view == "full-season":
        return (
            f"{alias}.model_version NOT LIKE '%-last-5' "
            f"AND {alias}.model_version NOT LIKE '%-last-10' "
            f"AND {alias}.model_version NOT LIKE '%-opponent-reaction'",
            (),
        )
    if model_view in ("last-5", "last-10", "opponent-reaction"):
        return f"{alias}.model_version LIKE ?", (f"%-{model_view}",)
    raise ValueError(f"Unsupported model view: {model_view}")


def _calibration_counts(
    database: Database,
    *,
    league_code: str,
    model_view: str,
) -> dict[str, int]:
    view_clause, view_params = _model_view_clause("f", model_view)
    rows = database.fetchall(
        f"""
        SELECT f.market, COUNT(DISTINCT f.forecast_id) AS sample_count
        FROM forecasts f
        JOIN forecast_scores fs ON fs.forecast_id = f.forecast_id
        WHERE f.league_code = ? AND {view_clause}
          AND fs.outcome_realized IS NOT NULL
        GROUP BY f.market
        """,
        (league_code, *view_params),
    )
    return {str(row["market"]): int(row["sample_count"]) for row in rows}


def _build_model_recommendation(
    rows: list[dict[str, Any]],
    *,
    calibration_counts: dict[str, int],
    minimum_calibration_samples: int,
) -> dict[str, Any]:
    candidates: list[dict[str, Any]] = []
    for row in rows:
        odds = row.get("odds_at_forecast")
        if odds is None:
            continue
        edge = _recommendation_edge(row, float(odds))
        expected_return = _expected_return(row, float(odds))
        if edge is None or edge <= 0.0 or expected_return is None or expected_return <= 0.0:
            continue
        candidate = dict(row)
        candidate["gap"] = edge
        candidate["expected_return"] = expected_return
        candidate["calibration_samples"] = calibration_counts.get(str(row["market"]), 0)
        candidates.append(candidate)

    if not candidates:
        return {
            "status": "no_positive_value",
            "candidate": None,
            "minimum_calibration_samples": minimum_calibration_samples,
        }
    selected = sorted(
        candidates,
        key=lambda item: (
            -float(item["expected_return"]),
            -float(item["gap"]),
            -float(item["probability"]),
            str(item["market"]),
            str(item["selection"]),
        ),
    )[0]
    return {
        "status": (
            "recommended"
            if selected["calibration_samples"] >= minimum_calibration_samples
            else "insufficient_calibration"
        ),
        "candidate": selected,
        "minimum_calibration_samples": minimum_calibration_samples,
    }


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


def _build_pick_slots(
    rows: list[dict[str, Any]],
    recommendations_cfg: dict[str, Any],
) -> dict[str, dict[str, Any] | None]:
    slots_cfg = recommendations_cfg.get("pick_slots")
    if not isinstance(slots_cfg, dict):
        raise KeyError("recommendations.pick_slots is required")

    slot_defs = (
        (
            "low_risk",
            lambda odds, probability: (
                odds <= float(slots_cfg["low_risk"]["max_odds"])
                and probability >= float(slots_cfg["low_risk"]["min_probability"])
            ),
            "Market odds <= configured max and model probability >= configured minimum",
        ),
        (
            "high_risk_high_probability",
            lambda odds, probability: (
                float(slots_cfg["high_risk_high_probability"]["min_odds"]) <= odds
                <= float(slots_cfg["high_risk_high_probability"]["max_odds"])
                and probability >= float(slots_cfg["high_risk_high_probability"]["min_probability"])
            ),
            "Market odds within configured high-risk range and model probability >= configured minimum",
        ),
        (
            "high_risk_low_probability",
            lambda odds, probability: (
                odds >= float(slots_cfg["high_risk_low_probability"]["min_odds"])
                and probability <= float(slots_cfg["high_risk_low_probability"]["max_probability"])
            ),
            "Market odds >= configured minimum and model probability <= configured maximum",
        ),
    )

    result: dict[str, dict[str, Any] | None] = {
        slot_name: None for slot_name, _qualifies, _rule in slot_defs
    }
    used_forecast_ids: set[str] = set()
    for slot_name, qualifies, rule in slot_defs:
        candidates: list[dict[str, Any]] = []
        for row in rows:
            forecast_id = str(row["forecast_id"])
            if forecast_id in used_forecast_ids:
                continue
            odds = row.get("odds_at_forecast")
            if odds is None:
                continue
            odds = float(odds)
            probability = float(row["probability"])
            if not qualifies(odds, probability):
                continue
            edge = _recommendation_edge(row, odds)
            if edge is None or edge <= 0.0:
                continue
            candidate = dict(row)
            candidate["gap"] = edge
            candidate["rule"] = rule
            candidates.append(candidate)
        if candidates:
            selected = sorted(
                candidates,
                key=lambda item: (
                    -float(item["gap"]),
                    -float(item["probability"]),
                    str(item["match_id"]),
                    str(item["selection"]),
                ),
            )[0]
            used_forecast_ids.add(str(selected["forecast_id"]))
            result[slot_name] = selected
    return result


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
        for item in longshots:
            item["recommendation_type"] = "longshot"
            item["calibration_status"] = "unvalidated"
            recommendations.append(item)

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

    # --- READ-ONLY API ENDPOINTS ---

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
        enabled_only: bool = False,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> list[dict[str, Any]]:
        where: list[str] = []
        params: list[Any] = []
        if sport_family:
            where.append("sport_family = ?")
            params.append(sport_family)
        if enabled_only:
            where.append("enabled = ?")
            params.append(True)
        sql = "SELECT * FROM league_registry"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY sport_family, league_code"
        rows = database.fetchall(sql, params)
        for r in rows:
            r["enabled"] = bool(r["enabled"])
            r["external_codes_json"] = _parse_json_field(r.get("external_codes_json"))
        return rows

    @app.get("/api/leagues/{league_code}/seasons")
    def list_league_seasons(
        league_code: str,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> list[str]:
        league = database.fetchone(
            "SELECT league_code FROM league_registry WHERE league_code = ?",
            (league_code,),
        )
        if league is None:
            raise HTTPException(status_code=404, detail="League not found")
        rows = database.fetchall(
            "SELECT season FROM matches WHERE league_code = ? GROUP BY season ORDER BY season DESC",
            (league_code,),
        )
        return [str(row["season"]) for row in rows]

    @app.get("/api/matches")
    def list_matches(
        league_code: str | None = None,
        season: str | None = None,
        sport_family: str | None = None,
        status: str | None = None,
        limit: int = Query(default=60, ge=1, le=2000),
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
    ) -> list[dict[str, Any]]:
        where = ["1=1"]
        params: list[Any] = []
        if league_code:
            where.append("m.league_code = ?")
            params.append(league_code)
        if season:
            where.append("m.season = ?")
            params.append(season)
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
            ORDER BY m.kickoff_at ASC, m.match_id ASC
            LIMIT ?
            """,
            params,
        )
        return rows

    @app.get("/api/matches/{match_id}/picks")
    def get_match_pick_slots(
        match_id: str,
        model_view: str = "full-season",
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        match = database.fetchone(
            "SELECT league_code FROM matches WHERE match_id = ?",
            (match_id,),
        )
        if match is None:
            raise HTTPException(status_code=404, detail="Match not found")
        try:
            current_view_clause, current_view_params = _model_view_clause("f", model_view)
            latest_view_clause, latest_view_params = _model_view_clause("lf", model_view)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        rows = database.fetchall(
            f"""
            SELECT f.*, lr.sport_family
            FROM forecasts f
            JOIN matches m ON m.match_id = f.match_id
            JOIN league_registry lr ON lr.league_code = f.league_code
            WHERE f.match_id = ? AND {current_view_clause}
              AND f.run_id = (
                SELECT lf.run_id
                FROM forecasts lf
                WHERE lf.match_id = ?
                  AND {latest_view_clause}
                ORDER BY lf.generated_at DESC, lf.run_id DESC
                LIMIT 1
              )
            """,
            (match_id, *current_view_params, match_id, *latest_view_params),
        )
        for row in rows:
            snapshot_rows = database.fetchall(
                """
                SELECT selection, line_value, decimal_odds
                FROM odds_snapshots
                WHERE match_id = ? AND market = ?
                  AND snapshot_kind = 'forecast_time'
                  AND captured_at <= ?
                ORDER BY captured_at DESC
                """,
                (match_id, row["market"], row["generated_at"]),
            )
            market_odds: dict[str, float] = {}
            line_value = row.get("line_value")
            for snapshot in snapshot_rows:
                snapshot_line = snapshot.get("line_value")
                same_line = (
                    (line_value is None and snapshot_line is None)
                    or (
                        line_value is not None
                        and snapshot_line is not None
                        and round(float(line_value), 2) == round(float(snapshot_line), 2)
                    )
                )
                selection = str(snapshot["selection"])
                if same_line and selection not in market_odds:
                    market_odds[selection] = float(snapshot["decimal_odds"])
            if len(market_odds) >= 2:
                selections = sorted(market_odds)
                vig_method = str(config.sport(str(row["sport_family"]))["vig_method_primary"])
                removed = remove_vig([market_odds[selection] for selection in selections], vig_method)
                if str(row["selection"]) in selections:
                    selected_index = selections.index(str(row["selection"]))
                    row["market_removed_probability"] = removed[selected_index]

        slots = _build_pick_slots(rows, config.raw["recommendations"])
        calibration_counts = _calibration_counts(
            database,
            league_code=str(match["league_code"]),
            model_view=model_view,
        )
        model_recommendation = _build_model_recommendation(
            rows,
            calibration_counts=calibration_counts,
            minimum_calibration_samples=int(config.governance["min_calibration_band_n"]),
        )
        return {
            "match_id": match_id,
            "model_view": model_view,
            "low_risk": slots["low_risk"] or {"status": "no pick"},
            "high_risk_high_probability": slots["high_risk_high_probability"] or {"status": "no pick"},
            "high_risk_low_probability": slots["high_risk_low_probability"] or {"status": "no pick"},
            "model_recommendation": model_recommendation,
        }

    @app.get("/api/matches/{match_id}/market-grid")
    def get_match_market_grid(
        match_id: str,
        model_view: str = "full-season",
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        match = database.fetchone(
            """
            SELECT m.*, lr.sport_family, lr.name AS league_name,
                   ht.name AS home_team_name, at.name AS away_team_name
            FROM matches m
            JOIN league_registry lr ON lr.league_code = m.league_code
            JOIN teams ht ON ht.team_id = m.home_team_id
            JOIN teams at ON at.team_id = m.away_team_id
            WHERE m.match_id = ?
            """,
            (match_id,),
        )
        if match is None:
            raise HTTPException(status_code=404, detail="Match not found")

        try:
            view_clause, view_params = _model_view_clause("f", model_view)
            latest_view_clause, latest_view_params = _model_view_clause("lf", model_view)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        rows = database.fetchall(
            f"""
            SELECT f.*, mr.n_training_matches, mr.as_of_cutoff AS model_as_of_cutoff
            FROM forecasts f
            JOIN model_runs mr ON mr.run_id = f.run_id
            WHERE f.match_id = ? AND {view_clause}
              AND f.run_id = (
                SELECT lf.run_id
                FROM forecasts lf
                JOIN model_runs lmr ON lmr.run_id = lf.run_id
                WHERE lf.match_id = ? AND {latest_view_clause}
                ORDER BY lf.generated_at DESC, lf.run_id DESC
                LIMIT 1
              )
            ORDER BY f.generated_at DESC, f.market ASC, f.selection ASC
            """,
            (match_id, *view_params, match_id, *latest_view_params),
        )
        grid: list[dict[str, Any]] = []
        for row in rows:
            snapshot_rows = database.fetchall(
                """
                SELECT selection, line_value, decimal_odds
                FROM odds_snapshots
                WHERE match_id = ? AND market = ? AND snapshot_kind = 'forecast_time'
                  AND captured_at <= ?
                ORDER BY captured_at DESC
                """,
                (match_id, row["market"], row["generated_at"]),
            )
            market_odds: dict[str, float] = {}
            line_value = row.get("line_value")
            for snapshot in snapshot_rows:
                snapshot_line = snapshot.get("line_value")
                same_line = (
                    (line_value is None and snapshot_line is None)
                    or (
                        line_value is not None
                        and snapshot_line is not None
                        and round(float(line_value), 2) == round(float(snapshot_line), 2)
                    )
                )
                selection = str(snapshot["selection"])
                if same_line and selection not in market_odds:
                    market_odds[selection] = float(snapshot["decimal_odds"])

            market_removed_probability = None
            if len(market_odds) >= 2:
                selections = sorted(market_odds)
                vig_method = str(config.sport(str(match["sport_family"]))["vig_method_primary"])
                removed = remove_vig([market_odds[selection] for selection in selections], vig_method)
                if str(row["selection"]) in selections:
                    market_removed_probability = removed[selections.index(str(row["selection"]))]

            probability = float(row["probability"])
            odds = row.get("odds_at_forecast")
            grid.append(
                {
                    "selection": str(row["selection"]),
                    "line": row.get("line_value"),
                    "market_odds": float(odds) if odds is not None else None,
                    "model_probability": probability,
                    "fair_odds": (1.0 / probability) if probability > 0.0 else None,
                    "market_probability": market_removed_probability,
                    "gap": (
                        probability - market_removed_probability
                        if market_removed_probability is not None
                        else None
                    ),
                    "sample_size": int(row["n_training_matches"]),
                    "market": str(row["market"]),
                    "odds_source": row.get("odds_source"),
                }
            )

        return {
            "match": {
                "match_id": match["match_id"],
                "league_code": match["league_code"],
                "sport_family": match["sport_family"],
                "league_name": match["league_name"],
                "season": match["season"],
                "matchday": match["matchday"],
                "kickoff_at": match["kickoff_at"],
                "status": match["status"],
                "home_team_name": match["home_team_name"],
                "away_team_name": match["away_team_name"],
            },
            "model_view": model_view,
            "grid": grid,
            "insufficient_data": model_view == "opponent-reaction" and not grid,
        }

    @app.post("/api/matches/{match_id}/player-projections")
    def get_player_projections(
        match_id: str,
        body: PlayerProjectionRequest,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        match = database.fetchone(
            """
            SELECT m.match_id, m.league_code, m.kickoff_at, m.status, lr.sport_family,
                   lr.news_cutoff_min
            FROM matches m
            JOIN league_registry lr ON lr.league_code = m.league_code
            WHERE m.match_id = ?
            """,
            (match_id,),
        )
        if match is None:
            raise HTTPException(status_code=404, detail="Match not found")
        if match["sport_family"] != "basketball":
            raise HTTPException(status_code=422, detail="Player projections are only available for basketball")
        if match["status"] != "scheduled":
            raise HTTPException(status_code=409, detail="Player projections require a scheduled match")
        kickoff = ensure_utc(match["kickoff_at"])
        assert kickoff is not None
        now = datetime.now(timezone.utc)
        if kickoff <= now:
            raise HTTPException(status_code=409, detail="Player projections are only available before kickoff")
        if len(set(body.markets)) != len(body.markets):
            raise HTTPException(status_code=422, detail="markets must not contain duplicates")
        if set(body.lines).difference(body.markets):
            raise HTTPException(status_code=422, detail="Each line must correspond to a requested market")
        if any(not math.isfinite(value) or value < 0 for value in body.lines.values()):
            raise HTTPException(status_code=422, detail="Lines must be finite and non-negative")

        sport_config = config.sport("basketball")
        cutoff = kickoff - timedelta(minutes=int(match["news_cutoff_min"]))
        projections = forecast_player_markets(
            database,
            league_code=str(match["league_code"]),
            player_id=body.person_id,
            markets=body.markets,
            as_of_cutoff=cutoff,
            lines=body.lines,
            lookback_games=int(sport_config.get("player_prop_lookback_games", 10)),
            minimum_games=int(sport_config.get("player_prop_minimum_games", 5)),
        )
        statuses = {str(projection["status"]) for projection in projections}
        projection_status = (
            "unvalidated"
            if statuses == {"unvalidated"}
            else "insufficient_data"
            if statuses == {"insufficient_data"}
            else "partial"
        )
        return {
            "match_id": match_id,
            "person_id": body.person_id,
            "as_of_cutoff": cutoff.isoformat().replace("+00:00", "Z"),
            "status": projection_status,
            "projections": projections,
            "disclaimer": "Research-only rolling baseline; not an availability model or validated betting edge.",
        }

    @app.get("/api/forecasts")
    def list_forecasts(
        league_code: str | None = None,
        match_id: str | None = None,
        market: str | None = None,
        model_view: str | None = None,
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
        if model_view:
            if model_view == "full-season":
                where.append("f.model_version NOT LIKE '%-last-5' AND f.model_version NOT LIKE '%-last-10' AND f.model_version NOT LIKE '%-opponent-reaction'")
            elif model_view in ("last-5", "last-10", "opponent-reaction"):
                where.append("f.model_version LIKE ?")
                params.append(f"%-{model_view}")
        if kickoff_date:
            day_start = datetime.combine(kickoff_date, datetime.min.time(), tzinfo=timezone.utc)
            day_end = day_start + timedelta(days=1)
            where.append("f.kickoff_at >= ? AND f.kickoff_at < ?")
            params.extend((day_start, day_end))
        params.append(limit)
        rows = database.fetchall(
            f"""
            SELECT f.*, mr.n_training_matches, mr.as_of_cutoff AS model_as_of_cutoff,
                   ht.name AS home_team_name, at.name AS away_team_name, m.status AS match_status
            FROM {source_table} f
            JOIN matches m ON m.match_id = f.match_id
            JOIN model_runs mr ON mr.run_id = f.run_id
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
        limit: int = Query(default=1000, ge=1, le=1000),
        model_view: str = "full-season",
        mode: Literal["market", "by_match"] = "market",
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> list[dict[str, Any]]:
        where = ["f.league_code = lr.league_code", "m.status = 'scheduled'", "m.kickoff_at > f.generated_at"]
        params: list[Any] = []
        try:
            view_clause, view_params = _model_view_clause("f", model_view)
            latest_view_clause, latest_view_params = _model_view_clause("lf", model_view)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        where.append(view_clause)
        params.extend(view_params)
        if league_code:
            where.append("f.league_code = ?")
            params.append(league_code)

        rows = database.fetchall(
            f"""
            SELECT f.*, ht.name AS home_team_name, at.name AS away_team_name,
                   m.kickoff_at AS match_kickoff, m.matchday, m.season,
                   lr.name AS league_name, lr.sport_family
            FROM forecasts f
            JOIN matches m ON m.match_id = f.match_id
            JOIN league_registry lr ON lr.league_code = f.league_code
            JOIN teams ht ON ht.team_id = m.home_team_id
            JOIN teams at ON at.team_id = m.away_team_id
            WHERE {' AND '.join(where)}
              AND f.run_id = (
                SELECT lf.run_id
                FROM forecasts lf
                WHERE lf.league_code = f.league_code
                  AND {latest_view_clause}
                GROUP BY lf.run_id
                ORDER BY MAX(lf.generated_at) DESC, lf.run_id DESC
                LIMIT 1
              )
            ORDER BY m.kickoff_at ASC, f.probability DESC
            """,
            (*params, *latest_view_params),
        )

        for row in rows:
            line_value = row.get("line_value")
            snapshot_rows = database.fetchall(
                """
                SELECT selection, line_value, decimal_odds
                FROM odds_snapshots
                WHERE match_id = ? AND market = ? AND snapshot_kind = 'forecast_time'
                  AND captured_at <= ?
                ORDER BY captured_at DESC
                """,
                (row["match_id"], row["market"], row["generated_at"]),
            )
            market_odds: dict[str, float] = {}
            for snapshot in snapshot_rows:
                snapshot_line = snapshot.get("line_value")
                same_line = (
                    (line_value is None and snapshot_line is None)
                    or (
                        line_value is not None
                        and snapshot_line is not None
                        and round(float(line_value), 2) == round(float(snapshot_line), 2)
                    )
                )
                selection = str(snapshot["selection"])
                if same_line and selection not in market_odds:
                    market_odds[selection] = float(snapshot["decimal_odds"])
            if len(market_odds) >= 2:
                selections = sorted(market_odds)
                odds = [market_odds[selection] for selection in selections]
                vig_method = str(config.sport(str(row["sport_family"]))["vig_method_primary"])
                removed = remove_vig(odds, vig_method)
                selected_index = selections.index(str(row["selection"]))
                row["market_removed_probability"] = removed[selected_index]

        if mode == "by_match":
            if not league_code:
                raise HTTPException(
                    status_code=422,
                    detail="league_code is required for by-match recommendations",
                )
            calibration_counts = _calibration_counts(
                database,
                league_code=league_code,
                model_view=model_view,
            )
            rows_by_match: dict[str, list[dict[str, Any]]] = {}
            for row in rows:
                rows_by_match.setdefault(str(row["match_id"]), []).append(row)
            match_recommendations: list[dict[str, Any]] = []
            minimum_calibration_samples = int(config.governance["min_calibration_band_n"])
            for match_rows in rows_by_match.values():
                first = match_rows[0]
                match_recommendations.append(
                    {
                        "match_id": first["match_id"],
                        "league_code": first["league_code"],
                        "league_name": first["league_name"],
                        "sport_family": first["sport_family"],
                        "season": first["season"],
                        "matchday": first["matchday"],
                        "kickoff_at": first["match_kickoff"],
                        "home_team_name": first["home_team_name"],
                        "away_team_name": first["away_team_name"],
                        "model_view": model_view,
                        "recommendation": _build_model_recommendation(
                            match_rows,
                            calibration_counts=calibration_counts,
                            minimum_calibration_samples=minimum_calibration_samples,
                        ),
                    }
                )
            return match_recommendations[:limit]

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

    @app.get("/api/holdout/readiness")
    def get_holdout_readiness(
        league_code: str,
        _actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        try:
            return check_holdout_readiness(database, config, league_code=league_code)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/actions/backtest")
    def api_backtest(
        body: BacktestRequest,
        actor: str = Depends(require_auth),
        database: Database = Depends(get_db),
        config: AppConfig = Depends(get_cfg),
    ) -> dict[str, Any]:
        readiness: dict[str, Any] | None = None
        if body.run_kind == "holdout":
            if body.allow_holdout_override:
                raise HTTPException(
                    status_code=409,
                    detail="Holdout overrides are not available from the site.",
                )
            try:
                readiness = check_holdout_readiness(
                    database,
                    config,
                    league_code=body.league_code,
                )
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            if not readiness["can_run"]:
                raise HTTPException(status_code=409, detail=readiness)
        try:
            result = run_backtest(
                database,
                config,
                league_code=body.league_code,
                run_kind=body.run_kind,
                use_team_news=body.use_team_news,
                allow_holdout_override=body.allow_holdout_override,
                actor=actor,
            )
            if readiness is not None:
                result["readiness"] = readiness
            return result
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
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

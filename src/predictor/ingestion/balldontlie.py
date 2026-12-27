"""balldontlie free-tier adapter for NBA schedules and final scores (cloud/Vercel safe)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..db import Database
from ..ids import ensure_utc
from .base import (
    finish_ingestion_run,
    resolve_or_create_team,
    start_ingestion_run,
    upsert_match,
)

SOURCE_NAME = "balldontlie"
BASE_URL = "https://api.balldontlie.io/v1"


def ingest_games_payload(
    db: Database,
    *,
    league_code: str,
    payload: dict[str, Any],
) -> dict[str, int]:
    games = payload.get("data", [])
    upserted = 0
    with db.connect() as conn:
        for g in games:
            home_obj = g.get("home_team") or {}
            away_obj = g.get("visitor_team") or {}
            home_raw = home_obj.get("full_name") or home_obj.get("name")
            away_raw = away_obj.get("full_name") or away_obj.get("name")
            dt_raw = g.get("datetime") or g.get("date")
            if not home_raw or not away_raw or not dt_raw:
                continue
            dt_text = str(dt_raw)
            if len(dt_text) == 10:
                dt_text = dt_text + "T23:00:00Z"
            ko = ensure_utc(dt_text)
            assert ko is not None
            raw_status = str(g.get("status", "")).lower()
            home_score = g.get("home_team_score")
            away_score = g.get("visitor_team_score")
            is_final = "final" in raw_status and home_score is not None and away_score is not None
            status = "finished" if is_final else ("postponed" if "postponed" in raw_status else "scheduled")
            period = g.get("period") or 4
            went_to_ot = bool(is_final and int(period) > 4)
            yr = g.get("season")
            season = f"{int(yr)}-{str(int(yr) + 1)[-2:]}" if yr else (
                f"{ko.year}-{str(ko.year + 1)[-2:]}" if ko.month >= 10 else f"{ko.year - 1}-{str(ko.year)[-2:]}"
            )
            home_id = resolve_or_create_team(
                db, league_code=league_code, source_name=SOURCE_NAME, raw_name=str(home_raw), conn=conn
            )
            away_id = resolve_or_create_team(
                db, league_code=league_code, source_name=SOURCE_NAME, raw_name=str(away_raw), conn=conn
            )
            fin_at = ko + timedelta(minutes=165) if status == "finished" else None
            upsert_match(
                db,
                league_code=league_code,
                season=season,
                home_team_id=home_id,
                away_team_id=away_id,
                kickoff_at=ko,
                status=status,
                source_name=SOURCE_NAME,
                external_match_id=str(g.get("id")) if g.get("id") is not None else None,
                home_score=int(home_score) if is_final else None,
                away_score=int(away_score) if is_final else None,
                went_to_ot=went_to_ot,
                finished_at=fin_at,
                result_ingested_at=datetime.now(timezone.utc) if is_final else None,
                conn=conn,
            )
            upserted += 1
    return {"matches_upserted": upserted}


def fetch_and_ingest_games(
    db: Database,
    *,
    league_code: str = "NBA",
    start_date: str | None = None,
    end_date: str | None = None,
    seasons: list[int] | None = None,
    api_key: str | None = None,
    per_page: int = 100,
    max_pages: int = 3,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    key = api_key or os.getenv("BALLDONTLIE_API_KEY", "")
    if not key:
        raise RuntimeError("BALLDONTLIE_API_KEY is not configured")

    # Without a date/season filter, balldontlie /v1/games returns games starting from 1979.
    # Default to a rolling recent + upcoming window that fits within the 5 req/min free tier.
    if not start_date and not end_date and not seasons:
        today = datetime.now(timezone.utc).date()
        start_date = (today - timedelta(days=30)).isoformat()
        end_date = (today + timedelta(days=14)).isoformat()

    ingestion_id = start_ingestion_run(
        db,
        source_name=SOURCE_NAME,
        sport_family="basketball",
        league_code=league_code,
        details={"start_date": start_date, "end_date": end_date, "seasons": seasons},
    )
    total_upserted = 0
    cursor: Any = None
    try:
        with httpx.Client(timeout=timeout_s) as client:
            for _ in range(max_pages):
                params: list[tuple[str, Any]] = [("per_page", per_page)]
                if start_date:
                    params.append(("start_date", start_date))
                if end_date:
                    params.append(("end_date", end_date))
                if seasons:
                    for s in seasons:
                        params.append(("seasons[]", s))
                if cursor is not None:
                    params.append(("cursor", cursor))
                resp = client.get(
                    f"{BASE_URL}/games",
                    headers={"Authorization": key},
                    params=params,
                )
                resp.raise_for_status()
                payload = resp.json()
                res = ingest_games_payload(db, league_code=league_code, payload=payload)
                total_upserted += res["matches_upserted"]
                cursor = (payload.get("meta") or {}).get("next_cursor")
                if not cursor:
                    break
        finish_ingestion_run(
            db,
            ingestion_id=ingestion_id,
            status="ok",
            rows_upserted=total_upserted,
            message=f"Synced {total_upserted} basketball games",
        )
        return {"ingestion_id": ingestion_id, "status": "ok", "matches_upserted": total_upserted}
    except Exception as exc:
        finish_ingestion_run(db, ingestion_id=ingestion_id, status="failed", message=str(exc))
        raise

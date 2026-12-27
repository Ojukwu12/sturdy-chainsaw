"""football-data.org free-tier fixture calendar & match status adapter."""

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

SOURCE_NAME = "football_data_org"
BASE_URL = "https://api.football-data.org/v4"

STATUS_MAP = {
    "SCHEDULED": "scheduled",
    "TIMED": "scheduled",
    "IN_PLAY": "scheduled",
    "PAUSED": "scheduled",
    "FINISHED": "finished",
    "POSTPONED": "postponed",
    "SUSPENDED": "postponed",
    "CANCELLED": "cancelled",
}


def _season_label_from_obj(season_obj: dict[str, Any] | None, kickoff_at: datetime) -> str:
    if season_obj and season_obj.get("startDate"):
        yr = int(str(season_obj["startDate"])[:4])
        return f"{yr}-{str(yr + 1)[-2:]}"
    yr = kickoff_at.year if kickoff_at.month >= 7 else kickoff_at.year - 1
    return f"{yr}-{str(yr + 1)[-2:]}"


def ingest_matches_payload(
    db: Database,
    *,
    league_code: str,
    payload: dict[str, Any],
) -> dict[str, int]:
    rows = payload.get("matches", [])
    upserted = 0
    with db.connect() as conn:
        for m in rows:
            home_raw = (m.get("homeTeam") or {}).get("name") or (m.get("homeTeam") or {}).get("shortName")
            away_raw = (m.get("awayTeam") or {}).get("name") or (m.get("awayTeam") or {}).get("shortName")
            utc_date = m.get("utcDate")
            if not home_raw or not away_raw or not utc_date:
                continue
            ko = ensure_utc(utc_date)
            assert ko is not None
            raw_status = str(m.get("status", "SCHEDULED")).upper()
            status = STATUS_MAP.get(raw_status, "scheduled")
            ft = (m.get("score") or {}).get("fullTime") or {}
            ht = (m.get("score") or {}).get("halfTime") or {}
            home_score = ft.get("home") if status == "finished" else None
            away_score = ft.get("away") if status == "finished" else None
            if status == "finished" and (home_score is None or away_score is None):
                status = "scheduled"
            fin_at = ko + timedelta(minutes=120) if status == "finished" else None
            season = _season_label_from_obj(m.get("season"), ko)
            home_id = resolve_or_create_team(
                db, league_code=league_code, source_name=SOURCE_NAME, raw_name=str(home_raw), conn=conn
            )
            away_id = resolve_or_create_team(
                db, league_code=league_code, source_name=SOURCE_NAME, raw_name=str(away_raw), conn=conn
            )
            match_id = upsert_match(
                db,
                league_code=league_code,
                season=season,
                matchday=m.get("matchday"),
                home_team_id=home_id,
                away_team_id=away_id,
                kickoff_at=ko,
                status=status,
                source_name=SOURCE_NAME,
                external_match_id=str(m.get("id")) if m.get("id") is not None else None,
                home_score=home_score,
                away_score=away_score,
                home_score_reg=home_score,
                away_score_reg=away_score,
                went_to_ot=False,
                finished_at=fin_at,
                result_ingested_at=datetime.now(timezone.utc) if status == "finished" else None,
                conn=conn,
            )
            if status == "finished" and ht.get("home") is not None and ht.get("away") is not None:
                db.execute(
                    """
                    UPDATE matches
                    SET home_half_score = ?, away_half_score = ?
                    WHERE match_id = ?
                    """,
                    (int(ht["home"]), int(ht["away"]), match_id),
                    conn=conn,
                )
            upserted += 1
    return {"matches_upserted": upserted}


def fetch_and_ingest_fixtures(
    db: Database,
    *,
    league_code: str,
    competition_code: str,
    api_token: str | None = None,
    season_year: int | None = None,
    status_filter: str | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    token = api_token or os.getenv("FOOTBALL_DATA_ORG_TOKEN", "")
    if not token:
        raise RuntimeError("FOOTBALL_DATA_ORG_TOKEN is not configured")

    ingestion_id = start_ingestion_run(
        db,
        source_name=SOURCE_NAME,
        sport_family="football",
        league_code=league_code,
        details={"competition_code": competition_code, "season_year": season_year},
    )
    params: dict[str, Any] = {}
    if season_year is not None:
        params["season"] = season_year
    if status_filter:
        params["status"] = status_filter
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.get(
                f"{BASE_URL}/competitions/{competition_code}/matches",
                headers={"X-Auth-Token": token},
                params=params,
            )
            resp.raise_for_status()
            payload = resp.json()
        res = ingest_matches_payload(db, league_code=league_code, payload=payload)
        finish_ingestion_run(
            db,
            ingestion_id=ingestion_id,
            status="ok",
            rows_upserted=res["matches_upserted"],
            message=f"Synced {res['matches_upserted']} fixtures",
            details=res,
        )
        return {"ingestion_id": ingestion_id, "status": "ok", **res}
    except Exception as exc:
        finish_ingestion_run(db, ingestion_id=ingestion_id, status="failed", message=str(exc))
        raise

"""The Odds API selective free-tier adapter with credit estimation & quota logging."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from typing import Any

import httpx

from ..db import Database
from ..ids import ensure_utc
from .base import (
    finish_ingestion_run,
    insert_odds_snapshot,
    resolve_or_create_team,
    start_ingestion_run,
    upsert_match,
)

SOURCE_NAME = "the_odds_api"
DEFAULT_BASE_URL = "https://api.the-odds-api.com/v4"


def estimate_credit_cost(regions: str, markets: str) -> int:
    """The Odds API charges (#markets * #regions) credits per odds call."""
    n_regions = len([r for r in regions.split(",") if r.strip()])
    n_markets = len([m for m in markets.split(",") if m.strip()])
    return max(1, n_regions * n_markets)


def _season_for_sport(sport_family: str, ko: datetime) -> str:
    if sport_family == "basketball":
        yr = ko.year if ko.month >= 10 else ko.year - 1
    else:
        yr = ko.year if ko.month >= 7 else ko.year - 1
    return f"{yr}-{str(yr + 1)[-2:]}"


def ingest_odds_events(
    db: Database,
    *,
    league_code: str,
    sport_family: str,
    events: list[dict[str, Any]],
    snapshot_kind: str = "poll",
    captured_at: datetime | None = None,
) -> dict[str, int]:
    """Ingest a list of Odds API event JSON objects into matches + odds_snapshots."""
    cap_ts = ensure_utc(captured_at) or datetime.now(timezone.utc)
    matches_upserted = 0
    odds_inserted = 0

    with db.connect() as conn:
        for ev in events:
            home_raw = (ev.get("home_team") or "").strip()
            away_raw = (ev.get("away_team") or "").strip()
            commence = ev.get("commence_time")
            if not home_raw or not away_raw or not commence:
                continue
            ko = ensure_utc(commence)
            assert ko is not None
            home_id = resolve_or_create_team(
                db, league_code=league_code, source_name=SOURCE_NAME, raw_name=home_raw, conn=conn
            )
            away_id = resolve_or_create_team(
                db, league_code=league_code, source_name=SOURCE_NAME, raw_name=away_raw, conn=conn
            )
            match_id = upsert_match(
                db,
                league_code=league_code,
                season=_season_for_sport(sport_family, ko),
                home_team_id=home_id,
                away_team_id=away_id,
                kickoff_at=ko,
                status="scheduled",
                source_name=SOURCE_NAME,
                external_match_id=str(ev.get("id")) if ev.get("id") else None,
                conn=conn,
            )
            matches_upserted += 1

            for bk in ev.get("bookmakers", []):
                bk_key = str(bk.get("key") or "unknown").lower()
                is_bm = bk_key == "pinnacle"
                for mkt in bk.get("markets", []):
                    mkey = str(mkt.get("key") or "").lower()
                    period = None
                    base_mkey = mkey
                    for quarter in range(1, 5):
                        suffix = f"_q{quarter}"
                        if mkey.endswith(suffix):
                            period = quarter
                            base_mkey = mkey[: -len(suffix)]
                            break
                    for out in mkt.get("outcomes", []):
                        price = out.get("price")
                        name = str(out.get("name") or "")
                        point = out.get("point")
                        if price is None or float(price) <= 1.0:
                            continue
                        if base_mkey == "h2h":
                            canon_mkt = (
                                f"quarter_{period}_moneyline"
                                if period is not None
                                else ("1x2" if sport_family == "football" else "moneyline")
                            )
                            if name == home_raw:
                                sel = "home"
                            elif name == away_raw:
                                sel = "away"
                            elif name.lower() == "draw":
                                sel = "draw"
                            else:
                                continue
                            lv = None
                        elif base_mkey == "totals":
                            canon_mkt = f"quarter_{period}_totals" if period is not None else "totals"
                            if name.lower().startswith("over"):
                                sel = "over"
                            elif name.lower().startswith("under"):
                                sel = "under"
                            else:
                                continue
                            lv = float(point) if point is not None else None
                        elif base_mkey == "spreads":
                            canon_mkt = (
                                f"quarter_{period}_spread"
                                if period is not None
                                else ("asian_handicap" if sport_family == "football" else "spread")
                            )
                            if name == home_raw:
                                sel = "home"
                            elif name == away_raw:
                                sel = "away"
                            else:
                                continue
                            lv = float(point) if point is not None else None
                        else:
                            continue

                        if insert_odds_snapshot(
                            db,
                            match_id=match_id,
                            source_name=SOURCE_NAME,
                            bookmaker=bk_key,
                            snapshot_kind=snapshot_kind,
                            captured_at=cap_ts,
                            market=canon_mkt,
                            selection=sel,
                            line_value=lv,
                            decimal_odds=float(price),
                            is_benchmark=is_bm,
                            conn=conn,
                        ):
                            odds_inserted += 1

    return {"matches_upserted": matches_upserted, "odds_inserted": odds_inserted}


def fetch_and_ingest_odds(
    db: Database,
    *,
    league_code: str,
    sport_family: str,
    sport_key: str,
    regions: str = "eu,us",
    markets: str = "h2h,spreads,totals",
    snapshot_kind: str = "forecast_time",
    api_key: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    key = api_key or os.getenv("THE_ODDS_API_KEY", "")
    if not key:
        raise RuntimeError("THE_ODDS_API_KEY is not configured")

    est_credits = estimate_credit_cost(regions, markets)
    endpoint = f"/sports/{sport_key}/odds"
    ingestion_id = start_ingestion_run(
        db,
        source_name=SOURCE_NAME,
        sport_family=sport_family,
        league_code=league_code,
        details={"sport_key": sport_key, "regions": regions, "markets": markets, "estimated_credits": est_credits},
    )
    try:
        with httpx.Client(timeout=timeout_s) as client:
            resp = client.get(
                f"{base_url}{endpoint}",
                params={
                    "apiKey": key,
                    "regions": regions,
                    "markets": markets,
                    "oddsFormat": "decimal",
                },
            )
            used_hdr = resp.headers.get("x-requests-last")
            rem_hdr = resp.headers.get("x-requests-remaining")
            credits_used = int(float(used_hdr)) if used_hdr else est_credits
            credits_remaining = int(float(rem_hdr)) if rem_hdr else None
            db.execute(
                """
                INSERT INTO api_quota_log (provider, league_code, endpoint, estimated_credits, credits_used, credits_remaining)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (SOURCE_NAME, league_code, endpoint, est_credits, credits_used, credits_remaining),
            )
            resp.raise_for_status()
            events = resp.json()

        res = ingest_odds_events(
            db,
            league_code=league_code,
            sport_family=sport_family,
            events=events if isinstance(events, list) else [],
            snapshot_kind=snapshot_kind,
        )
        finish_ingestion_run(
            db,
            ingestion_id=ingestion_id,
            status="ok",
            rows_upserted=res["matches_upserted"] + res["odds_inserted"],
            credits_used=credits_used,
            credits_remaining=credits_remaining,
            message=f"Captured {res['odds_inserted']} odds across {res['matches_upserted']} events",
            details=res,
        )
        return {
            "ingestion_id": ingestion_id,
            "status": "ok",
            "estimated_credits": est_credits,
            "credits_used": credits_used,
            "credits_remaining": credits_remaining,
            **res,
        }
    except Exception as exc:
        finish_ingestion_run(db, ingestion_id=ingestion_id, status="failed", message=str(exc))
        raise

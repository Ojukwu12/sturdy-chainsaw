"""football-data.co.uk historical CSV adapter (results + closing benchmark odds)."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..db import Database
from .base import (
    finish_ingestion_run,
    insert_odds_snapshot,
    resolve_or_create_team,
    start_ingestion_run,
    upsert_match,
)

SOURCE_NAME = "football_data_co_uk"
BASE_URL = "https://www.football-data.co.uk/mmz4281"


def season_to_fd_code(season: str) -> str:
    """Convert '2024-25' or '2024/2025' or '2425' to football-data.co.uk code '2425'."""
    digits = "".join(ch for ch in season if ch.isdigit())
    if len(digits) == 4:
        return digits
    if len(digits) == 6:
        return digits[2:4] + digits[4:6]
    if len(digits) == 8:
        return digits[2:4] + digits[6:8]
    raise ValueError(f"Unrecognized season format: {season}")


def recent_completed_seasons(n_seasons: int, reference_dt: datetime | None = None) -> list[str]:
    """Return the n most recent football seasons (e.g. ['2019-20', ..., '2025-26'])."""
    ref = reference_dt or datetime.now(timezone.utc)
    # European seasons roll over in July/August
    end_year = ref.year if ref.month >= 7 else ref.year - 1
    seasons: list[str] = []
    for y in range(end_year - n_seasons + 1, end_year + 1):
        seasons.append(f"{y}-{str(y + 1)[-2:]}")
    return seasons


def _parse_dt(date_str: str, time_str: str | None) -> datetime:
    d_raw = date_str.strip()
    t_raw = (time_str or "").strip() or "15:00"
    for dfmt in ("%d/%m/%Y", "%d/%m/%y", "%Y-%m-%d"):
        try:
            d = datetime.strptime(d_raw, dfmt)
            break
        except ValueError:
            continue
    else:
        raise ValueError(f"Unparseable date: {date_str!r}")
    try:
        t = datetime.strptime(t_raw, "%H:%M").time()
    except ValueError:
        t = datetime.strptime("15:00", "%H:%M").time()
    return datetime(d.year, d.month, d.day, t.hour, t.minute, tzinfo=timezone.utc)


def _to_float(val: str | None) -> float | None:
    if val is None:
        return None
    text = val.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _to_int(val: str | None) -> int | None:
    f = _to_float(val)
    return int(round(f)) if f is not None else None


def ingest_csv_text(
    db: Database,
    *,
    league_code: str,
    season: str,
    csv_text: str,
    source_name: str = SOURCE_NAME,
) -> dict[str, int]:
    """Parse and idempotently ingest a football-data.co.uk CSV string."""
    # Strip UTF-8 BOM if present
    cleaned_text = csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(cleaned_text))
    matches_upserted = 0
    odds_inserted = 0
    skipped = 0

    with db.connect() as conn:
        for row in reader:
            home_raw = (row.get("HomeTeam") or "").strip()
            away_raw = (row.get("AwayTeam") or "").strip()
            date_raw = (row.get("Date") or "").strip()
            if not home_raw or not away_raw or not date_raw:
                skipped += 1
                continue
            ko = _parse_dt(date_raw, row.get("Time"))
            home_score = _to_int(row.get("FTHG"))
            away_score = _to_int(row.get("FTAG"))
            status = "finished" if (home_score is not None and away_score is not None) else "scheduled"
            fin_at = ko + timedelta(minutes=120) if status == "finished" else None
            # For historical CSV loads, result_ingested_at equals finished_at so as_of backtests work accurately
            res_ing_at = fin_at

            home_id = resolve_or_create_team(
                db, league_code=league_code, source_name=source_name, raw_name=home_raw, conn=conn
            )
            away_id = resolve_or_create_team(
                db, league_code=league_code, source_name=source_name, raw_name=away_raw, conn=conn
            )
            ext_id = f"{season}:{date_raw}:{home_raw}:{away_raw}"
            match_id = upsert_match(
                db,
                league_code=league_code,
                season=season,
                home_team_id=home_id,
                away_team_id=away_id,
                kickoff_at=ko,
                status=status,
                source_name=source_name,
                external_match_id=ext_id,
                home_score=home_score,
                away_score=away_score,
                home_score_reg=home_score,
                away_score_reg=away_score,
                went_to_ot=False,
                finished_at=fin_at,
                result_ingested_at=res_ing_at,
                conn=conn,
            )
            matches_upserted += 1

            # Closing benchmark snapshots strictly tagged snapshot_kind='closing'
            close_ts = ko - timedelta(minutes=1)
            odds_specs: list[tuple[str, str, str, float | None, str, bool]] = [
                # Pinnacle closing 1X2 (primary benchmark)
                ("pinnacle", "1x2", "home", None, "PSCH", True),
                ("pinnacle", "1x2", "draw", None, "PSCD", True),
                ("pinnacle", "1x2", "away", None, "PSCA", True),
                # Market average closing 1X2 (fallback benchmark)
                ("market_avg", "1x2", "home", None, "AvgCH", False),
                ("market_avg", "1x2", "draw", None, "AvgCD", False),
                ("market_avg", "1x2", "away", None, "AvgCA", False),
                # Totals 2.5 closing
                ("pinnacle", "totals", "over", 2.5, "PC>2.5", True),
                ("pinnacle", "totals", "under", 2.5, "PC<2.5", True),
                ("market_avg", "totals", "over", 2.5, "AvgC>2.5", False),
                ("market_avg", "totals", "under", 2.5, "AvgC<2.5", False),
            ]
            for bk, mkt, sel, lv, col, is_bm in odds_specs:
                odd_val = _to_float(row.get(col))
                if odd_val and odd_val > 1.0:
                    if insert_odds_snapshot(
                        db,
                        match_id=match_id,
                        source_name=source_name,
                        bookmaker=bk,
                        snapshot_kind="closing",
                        captured_at=close_ts,
                        market=mkt,
                        selection=sel,
                        line_value=lv,
                        decimal_odds=odd_val,
                        is_benchmark=is_bm,
                        conn=conn,
                    ):
                        odds_inserted += 1

            # Closing Asian Handicap line (dynamic line from AHCh)
            ah_line = _to_float(row.get("AHCh"))
            if ah_line is not None:
                for bk, h_col, a_col, is_bm in (
                    ("pinnacle", "PAHH", "PAHA", True),
                    ("market_avg", "AvgCAHH", "AvgCAHA", False),
                ):
                    h_odd = _to_float(row.get(h_col))
                    a_odd = _to_float(row.get(a_col))
                    if h_odd and h_odd > 1.0:
                        if insert_odds_snapshot(
                            db,
                            match_id=match_id,
                            source_name=source_name,
                            bookmaker=bk,
                            snapshot_kind="closing",
                            captured_at=close_ts,
                            market="asian_handicap",
                            selection="home",
                            line_value=ah_line,
                            decimal_odds=h_odd,
                            is_benchmark=is_bm,
                            conn=conn,
                        ):
                            odds_inserted += 1
                    if a_odd and a_odd > 1.0:
                        if insert_odds_snapshot(
                            db,
                            match_id=match_id,
                            source_name=source_name,
                            bookmaker=bk,
                            snapshot_kind="closing",
                            captured_at=close_ts,
                            market="asian_handicap",
                            selection="away",
                            line_value=-ah_line,
                            decimal_odds=a_odd,
                            is_benchmark=is_bm,
                            conn=conn,
                        ):
                            odds_inserted += 1

            # Opening snapshots (for diagnostics only; never substituted for missing forecast-time)
            open_ts = ko - timedelta(hours=48)
            for bk, col, sel in (("pinnacle", "PSH", "home"), ("pinnacle", "PSD", "draw"), ("pinnacle", "PSA", "away")):
                odd_val = _to_float(row.get(col))
                if odd_val and odd_val > 1.0:
                    if insert_odds_snapshot(
                        db,
                        match_id=match_id,
                        source_name=source_name,
                        bookmaker=bk,
                        snapshot_kind="opening",
                        captured_at=open_ts,
                        market="1x2",
                        selection=sel,
                        line_value=None,
                        decimal_odds=odd_val,
                        is_benchmark=False,
                        conn=conn,
                    ):
                        odds_inserted += 1

    return {"matches_upserted": matches_upserted, "odds_inserted": odds_inserted, "skipped": skipped}


def fetch_and_ingest_seasons(
    db: Database,
    *,
    league_code: str,
    fd_div_code: str,
    seasons: list[str],
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Download football-data.co.uk CSVs for the requested seasons and ingest idempotently."""
    ingestion_id = start_ingestion_run(
        db,
        source_name=SOURCE_NAME,
        sport_family="football",
        league_code=league_code,
        details={"fd_div_code": fd_div_code, "seasons": seasons},
    )
    total_matches = 0
    total_odds = 0
    season_results: dict[str, Any] = {}
    errors: list[str] = []

    try:
        with httpx.Client(timeout=timeout_s, follow_redirects=True) as client:
            for season in seasons:
                s_code = season_to_fd_code(season)
                url = f"{BASE_URL}/{s_code}/{fd_div_code}.csv"
                try:
                    resp = client.get(url)
                    if resp.status_code != 200:
                        errors.append(f"{season}: HTTP {resp.status_code}")
                        continue
                    res = ingest_csv_text(db, league_code=league_code, season=season, csv_text=resp.text)
                    season_results[season] = res
                    total_matches += res["matches_upserted"]
                    total_odds += res["odds_inserted"]
                except Exception as exc:
                    errors.append(f"{season}: {exc}")
        status = "ok" if not errors else ("partial" if total_matches > 0 else "failed")
        finish_ingestion_run(
            db,
            ingestion_id=ingestion_id,
            status=status,
            rows_upserted=total_matches + total_odds,
            message="; ".join(errors) if errors else f"Ingested {len(season_results)} seasons",
            details={"seasons": season_results, "errors": errors},
        )
        return {
            "ingestion_id": ingestion_id,
            "status": status,
            "matches_upserted": total_matches,
            "odds_inserted": total_odds,
            "seasons": season_results,
            "errors": errors,
        }
    except Exception as exc:
        finish_ingestion_run(db, ingestion_id=ingestion_id, status="failed", message=str(exc))
        raise

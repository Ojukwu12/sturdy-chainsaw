"""football-data.co.uk historical CSV adapter (results + closing benchmark odds).

Uses bulk executemany batch writes (~6 SQL round-trips per season instead of ~9,500)
so syncing 7 seasons over remote Neon Postgres finishes in seconds inside Vercel limits.
"""

from __future__ import annotations

import csv
import hashlib
import io
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from ..db import Database
from ..ids import canonical_team_id, deterministic_match_id, ensure_utc, utcnow
from .base import finish_ingestion_run, start_ingestion_run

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
    """Return the n most recent football seasons (e.g. ['2020-21', ..., '2026-27'])."""
    ref = reference_dt or datetime.now(timezone.utc)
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


def _norm_ts(db: Database, dt: datetime | None) -> Any:
    if dt is None:
        return None
    return ensure_utc(dt) if db.is_postgres else ensure_utc(dt).isoformat().replace("+00:00", "Z")


def ingest_csv_text(
    db: Database,
    *,
    league_code: str,
    season: str,
    csv_text: str,
    source_name: str = SOURCE_NAME,
    source_url: str | None = None,
    downloaded_at: datetime | None = None,
    source_checksum: str | None = None,
) -> dict[str, Any]:
    """Parse and idempotently bulk-ingest a football-data.co.uk CSV string."""
    cleaned_text = csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(cleaned_text))
    parsed_rows: list[dict[str, Any]] = []
    raw_teams: set[str] = set()
    skipped = 0
    rejected_rows: list[dict[str, Any]] = []
    rows_read = 0

    for row in reader:
        rows_read += 1
        line_number = rows_read + 1
        home_raw = (row.get("HomeTeam") or "").strip()
        away_raw = (row.get("AwayTeam") or "").strip()
        date_raw = (row.get("Date") or "").strip()
        reasons: list[str] = []
        if not home_raw:
            reasons.append("HomeTeam is required")
        if not away_raw:
            reasons.append("AwayTeam is required")
        if not date_raw:
            reasons.append("Date is required")

        ko: datetime | None = None
        if date_raw:
            try:
                ko = _parse_dt(date_raw, row.get("Time"))
            except ValueError as exc:
                reasons.append(str(exc))

        home_score = _to_int(row.get("FTHG"))
        away_score = _to_int(row.get("FTAG"))
        if not (row.get("FTHG") or "").strip():
            reasons.append("FTHG is required")
        elif home_score is None:
            reasons.append(f"FTHG must be numeric, got {row.get('FTHG')!r}")
        if not (row.get("FTAG") or "").strip():
            reasons.append("FTAG is required")
        elif away_score is None:
            reasons.append(f"FTAG must be numeric, got {row.get('FTAG')!r}")

        if reasons:
            rejected_rows.append(
                {
                    "line": line_number,
                    "row": line_number - 1,
                    "reasons": reasons,
                }
            )
            skipped += 1
            continue
        assert ko is not None
        status = "finished" if (home_score is not None and away_score is not None) else "scheduled"
        fin_at = ko + timedelta(minutes=120) if status == "finished" else None
        raw_teams.add(home_raw)
        raw_teams.add(away_raw)
        parsed_rows.append(
            {
                "row": row,
                "home_raw": home_raw,
                "away_raw": away_raw,
                "date_raw": date_raw,
                "ko": ko,
                "home_score": home_score,
                "away_score": away_score,
                "status": status,
                "fin_at": fin_at,
                "ext_id": f"{season}:{date_raw}:{home_raw}:{away_raw}",
            }
        )

    matchday_by_date: dict[Any, int] = {}
    for matchday, fixture_date in enumerate(sorted({item["ko"].date() for item in parsed_rows}), start=1):
        matchday_by_date[fixture_date] = matchday
    for item in parsed_rows:
        item["matchday"] = matchday_by_date[item["ko"].date()]

    source_checksum = source_checksum or hashlib.sha256(cleaned_text.encode("utf-8")).hexdigest()
    download_timestamp = ensure_utc(downloaded_at or utcnow())
    provenance = {
        "source_url": source_url,
        "downloaded_at": download_timestamp.isoformat().replace("+00:00", "Z"),
        "source_checksum_sha256": source_checksum,
    }

    if not parsed_rows:
        return {
            "matches_upserted": 0,
            "odds_inserted": 0,
            "skipped": skipped,
            "rows_read": rows_read,
            "accepted": 0,
            "rejected": rejected_rows,
            "provenance": provenance,
        }

    now = utcnow()
    now_param = _norm_ts(db, now)

    with db.connect() as conn:
        # 1. Resolve/create all teams & aliases in bulk
        alias_rows = db.fetchall(
            "SELECT raw_alias, canonical_team_id FROM team_aliases WHERE league_code = ? AND source_name = ?",
            (league_code, source_name),
            conn=conn,
        )
        alias_map = {str(r["raw_alias"]): str(r["canonical_team_id"]) for r in alias_rows}

        team_rows = db.fetchall(
            "SELECT team_id FROM teams WHERE league_code = ?",
            (league_code,),
            conn=conn,
        )
        existing_teams = {str(r["team_id"]) for r in team_rows}

        new_teams: list[tuple[Any, ...]] = []
        new_aliases: list[tuple[Any, ...]] = []
        for raw_name in sorted(raw_teams):
            if raw_name in alias_map:
                continue
            tid = canonical_team_id(league_code, raw_name)
            if tid not in existing_teams:
                new_teams.append((tid, league_code, raw_name, raw_name[:24], True if db.is_postgres else 1))
                existing_teams.add(tid)
            new_aliases.append((league_code, tid, source_name, raw_name))
            alias_map[raw_name] = tid

        cur = conn.cursor()
        if new_teams:
            q_team = (
                "INSERT INTO teams (team_id, league_code, name, short_name, is_active) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (team_id) DO NOTHING"
                if db.is_postgres
                else "INSERT OR IGNORE INTO teams (team_id, league_code, name, short_name, is_active) "
                "VALUES (?, ?, ?, ?, ?)"
            )
            cur.executemany(q_team, new_teams)

        if new_aliases:
            q_alias = (
                "INSERT INTO team_aliases (league_code, canonical_team_id, source_name, raw_alias) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (league_code, source_name, raw_alias) DO NOTHING"
                if db.is_postgres
                else "INSERT OR IGNORE INTO team_aliases (league_code, canonical_team_id, source_name, raw_alias) "
                "VALUES (?, ?, ?, ?)"
            )
            cur.executemany(q_alias, new_aliases)

        # 2. Resolve existing match_source_ids in bulk
        src_rows = db.fetchall(
            "SELECT external_match_id, match_id FROM match_source_ids WHERE source_name = ?",
            (source_name,),
            conn=conn,
        )
        src_map = {str(r["external_match_id"]): str(r["match_id"]) for r in src_rows}

        match_params: list[tuple[Any, ...]] = []
        src_id_params: list[tuple[Any, ...]] = []
        stat_params: list[tuple[Any, ...]] = []
        odds_params: list[tuple[Any, ...]] = []
        stat_columns = (
            "home_half_score",
            "away_half_score",
            "home_corners",
            "away_corners",
            "home_first_half_corners",
            "away_first_half_corners",
        )
        odds_specs: tuple[tuple[str, str, str, float | None, str, bool], ...] = (
            ("pinnacle", "1x2", "home", None, "PSCH", True),
            ("pinnacle", "1x2", "draw", None, "PSCD", True),
            ("pinnacle", "1x2", "away", None, "PSCA", True),
            ("market_avg", "1x2", "home", None, "AvgCH", False),
            ("market_avg", "1x2", "draw", None, "AvgCD", False),
            ("market_avg", "1x2", "away", None, "AvgCA", False),
            ("pinnacle", "totals", "over", 2.5, "PC>2.5", True),
            ("pinnacle", "totals", "under", 2.5, "PC<2.5", True),
            ("market_avg", "totals", "over", 2.5, "AvgC>2.5", False),
            ("market_avg", "totals", "under", 2.5, "AvgC<2.5", False),
        )

        for item in parsed_rows:
            home_id = alias_map[item["home_raw"]]
            away_id = alias_map[item["away_raw"]]
            ko: datetime = item["ko"]
            fin_at: datetime | None = item["fin_at"]
            ext_id: str = item["ext_id"]
            match_id = src_map.get(ext_id) or deterministic_match_id(
                league_code, season, home_id, away_id, ko
            )
            src_map[ext_id] = match_id

            match_params.append(
                (
                    match_id,
                    league_code,
                    season,
                    item["matchday"],
                    home_id,
                    away_id,
                    _norm_ts(db, ko),
                    _norm_ts(db, fin_at),
                    _norm_ts(db, fin_at),
                    item["status"],
                    item["home_score"],
                    item["away_score"],
                    item["home_score"],
                    item["away_score"],
                    False if db.is_postgres else 0,
                    now_param,
                )
            )
            src_id_params.append((match_id, source_name, ext_id))

            row = item["row"]
            stat_values = (
                _to_int(row.get("HTHG")),
                _to_int(row.get("HTAG")),
                _to_int(row.get("HC")),
                _to_int(row.get("AC")),
                _to_int(row.get("1HHC") or row.get("FHHC")),
                _to_int(row.get("1HAC") or row.get("FHAC")),
            )
            if any(value is not None for value in stat_values):
                stat_params.append((*stat_values, match_id))

            close_ts = _norm_ts(db, ko - timedelta(minutes=1))
            for bk, mkt, sel, lv, col, is_bm in odds_specs:
                odd_val = _to_float(row.get(col))
                if odd_val and odd_val > 1.0:
                    odds_params.append(
                        (
                            match_id,
                            source_name,
                            bk,
                            "closing",
                            close_ts,
                            mkt,
                            sel,
                            lv,
                            round(odd_val, 4),
                            is_bm if db.is_postgres else (1 if is_bm else 0),
                        )
                    )

            ah_line = _to_float(row.get("AHCh"))
            if ah_line is not None:
                for bk, h_col, a_col, is_bm in (
                    ("pinnacle", "PAHH", "PAHA", True),
                    ("market_avg", "AvgCAHH", "AvgCAHA", False),
                ):
                    h_odd = _to_float(row.get(h_col))
                    a_odd = _to_float(row.get(a_col))
                    bm_val = is_bm if db.is_postgres else (1 if is_bm else 0)
                    if h_odd and h_odd > 1.0:
                        odds_params.append(
                            (match_id, source_name, bk, "closing", close_ts, "asian_handicap", "home", round(ah_line, 2), round(h_odd, 4), bm_val)
                        )
                    if a_odd and a_odd > 1.0:
                        odds_params.append(
                            (match_id, source_name, bk, "closing", close_ts, "asian_handicap", "away", round(-ah_line, 2), round(a_odd, 4), bm_val)
                        )

            open_ts = _norm_ts(db, ko - timedelta(hours=48))
            bm_false = False if db.is_postgres else 0
            for col, sel in (("PSH", "home"), ("PSD", "draw"), ("PSA", "away")):
                odd_val = _to_float(row.get(col))
                if odd_val and odd_val > 1.0:
                    odds_params.append(
                        (match_id, source_name, "pinnacle", "opening", open_ts, "1x2", sel, None, round(odd_val, 4), bm_false)
                    )

        # 3. Bulk upsert matches
        if db.is_postgres:
            q_match = """
                INSERT INTO matches (
                  match_id, league_code, season, matchday, home_team_id, away_team_id,
                  kickoff_at, finished_at, result_ingested_at, status,
                  home_score, away_score, home_score_reg, away_score_reg, went_to_ot, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (match_id) DO UPDATE SET
                  matchday = EXCLUDED.matchday,
                  kickoff_at = EXCLUDED.kickoff_at,
                  finished_at = COALESCE(EXCLUDED.finished_at, matches.finished_at),
                  result_ingested_at = COALESCE(EXCLUDED.result_ingested_at, matches.result_ingested_at),
                  status = EXCLUDED.status,
                  home_score = COALESCE(EXCLUDED.home_score, matches.home_score),
                  away_score = COALESCE(EXCLUDED.away_score, matches.away_score),
                  home_score_reg = COALESCE(EXCLUDED.home_score_reg, matches.home_score_reg),
                  away_score_reg = COALESCE(EXCLUDED.away_score_reg, matches.away_score_reg),
                  updated_at = EXCLUDED.updated_at
            """
        else:
            q_match = """
                INSERT INTO matches (
                  match_id, league_code, season, matchday, home_team_id, away_team_id,
                  kickoff_at, finished_at, result_ingested_at, status,
                  home_score, away_score, home_score_reg, away_score_reg, went_to_ot, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (match_id) DO UPDATE SET
                  matchday = excluded.matchday,
                  kickoff_at = excluded.kickoff_at,
                  finished_at = COALESCE(excluded.finished_at, matches.finished_at),
                  result_ingested_at = COALESCE(excluded.result_ingested_at, matches.result_ingested_at),
                  status = excluded.status,
                  home_score = COALESCE(excluded.home_score, matches.home_score),
                  away_score = COALESCE(excluded.away_score, matches.away_score),
                  home_score_reg = COALESCE(excluded.home_score_reg, matches.home_score_reg),
                  away_score_reg = COALESCE(excluded.away_score_reg, matches.away_score_reg),
                  updated_at = excluded.updated_at
            """
        cur.executemany(q_match, match_params)

        if stat_params:
            q_stats = (
                f"UPDATE matches SET {', '.join(f'{column} = COALESCE(%s, {column})' for column in stat_columns)} "
                "WHERE match_id = %s"
                if db.is_postgres
                else f"UPDATE matches SET {', '.join(f'{column} = COALESCE(?, {column})' for column in stat_columns)} "
                "WHERE match_id = ?"
            )
            cur.executemany(q_stats, stat_params)

        # 4. Bulk insert source IDs
        q_src = (
            "INSERT INTO match_source_ids (match_id, source_name, external_match_id) "
            "VALUES (%s, %s, %s) ON CONFLICT (source_name, external_match_id) DO NOTHING"
            if db.is_postgres
            else "INSERT OR IGNORE INTO match_source_ids (match_id, source_name, external_match_id) "
            "VALUES (?, ?, ?)"
        )
        cur.executemany(q_src, src_id_params)

        # 5. Bulk insert odds snapshots and compute exact delta count
        odds_inserted = 0
        if odds_params:
            before_row = db.fetchone(
                "SELECT COUNT(*) AS n FROM odds_snapshots WHERE source_name = ?",
                (source_name,),
                conn=conn,
            )
            before_n = int(before_row["n"]) if before_row else 0
            q_odds = (
                """
                INSERT INTO odds_snapshots (
                  match_id, source_name, bookmaker, snapshot_kind, captured_at,
                  market, selection, line_value, decimal_odds, is_benchmark
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT DO NOTHING
                """
                if db.is_postgres
                else """
                INSERT OR IGNORE INTO odds_snapshots (
                  match_id, source_name, bookmaker, snapshot_kind, captured_at,
                  market, selection, line_value, decimal_odds, is_benchmark
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """
            )
            cur.executemany(q_odds, odds_params)
            after_row = db.fetchone(
                "SELECT COUNT(*) AS n FROM odds_snapshots WHERE source_name = ?",
                (source_name,),
                conn=conn,
            )
            after_n = int(after_row["n"]) if after_row else before_n
            odds_inserted = max(0, after_n - before_n)

    return {
        "matches_upserted": len(match_params),
        "odds_inserted": odds_inserted,
        "skipped": skipped,
        "rows_read": rows_read,
        "accepted": len(parsed_rows),
        "rejected": rejected_rows,
        "provenance": provenance,
    }


def fetch_and_ingest_seasons(
    db: Database,
    *,
    league_code: str,
    fd_div_code: str,
    seasons: list[str],
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    """Download football-data.co.uk CSVs for the requested seasons and bulk-ingest idempotently."""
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
                    res = ingest_csv_text(
                        db,
                        league_code=league_code,
                        season=season,
                        csv_text=resp.text,
                        source_url=url,
                        downloaded_at=utcnow(),
                        source_checksum=hashlib.sha256(resp.content).hexdigest(),
                    )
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
            details={
                "seasons": season_results,
                "errors": errors,
                "source_files": {
                    season: result.get("provenance")
                    for season, result in season_results.items()
                },
            },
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

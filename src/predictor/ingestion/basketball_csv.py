"""Historical basketball CSV importer (NBA / CBA results + optional closing odds)."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timedelta, timezone

from ..db import Database
from .base import insert_odds_snapshot, resolve_or_create_team, upsert_match

SOURCE_NAME = "basketball_csv"


def ingest_basketball_csv_text(
    db: Database,
    *,
    league_code: str,
    csv_text: str,
    source_name: str = SOURCE_NAME,
) -> dict[str, int]:
    """Ingest CSV with columns: date,season,home_team,away_team,home_score,away_score[,went_to_ot,ml_home,ml_away,spread_line,spread_home_odds,spread_away_odds,total_line,over_odds,under_odds]."""
    reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")))
    matches_upserted = 0
    odds_inserted = 0

    with db.connect() as conn:
        for row in reader:
            date_raw = (row.get("date") or "").strip()
            home_raw = (row.get("home_team") or "").strip()
            away_raw = (row.get("away_team") or "").strip()
            if not date_raw or not home_raw or not away_raw:
                continue
            dt_text = date_raw if "T" in date_raw else f"{date_raw}T23:00:00Z"
            ko = datetime.fromisoformat(dt_text.replace("Z", "+00:00")).astimezone(timezone.utc)
            season = (row.get("season") or "").strip() or (
                f"{ko.year}-{str(ko.year + 1)[-2:]}" if ko.month >= 10 else f"{ko.year - 1}-{str(ko.year)[-2:]}"
            )
            hs_raw = (row.get("home_score") or "").strip()
            as_raw = (row.get("away_score") or "").strip()
            has_score = bool(hs_raw and as_raw)
            hs = int(float(hs_raw)) if has_score else None
            asc = int(float(as_raw)) if has_score else None
            quarter_scores: dict[str, int | None] = {}
            for quarter in range(1, 5):
                for side in ("home", "away"):
                    aliases = (
                        f"{side}_q{quarter}_score",
                        f"q{quarter}_{side}_score",
                        f"q{quarter}_{side}",
                        f"{side}_q{quarter}",
                    )
                    raw = next((row.get(key) for key in aliases if row.get(key) not in (None, "")), None)
                    quarter_scores[f"{side}_q{quarter}_score"] = int(float(raw)) if raw is not None else None
            has_quarters = all(value is not None for value in quarter_scores.values())
            home_reg = sum(int(quarter_scores[f"home_q{i}_score"]) for i in range(1, 5)) if has_quarters else None
            away_reg = sum(int(quarter_scores[f"away_q{i}_score"]) for i in range(1, 5)) if has_quarters else None
            ot_raw = (row.get("went_to_ot") or "0").strip().lower()
            went_to_ot = ot_raw in ("1", "true", "yes", "ot")
            status = "finished" if has_score else "scheduled"
            fin_at = ko + timedelta(minutes=165) if has_score else None

            home_id = resolve_or_create_team(
                db, league_code=league_code, source_name=source_name, raw_name=home_raw, conn=conn
            )
            away_id = resolve_or_create_team(
                db, league_code=league_code, source_name=source_name, raw_name=away_raw, conn=conn
            )
            match_id = upsert_match(
                db,
                league_code=league_code,
                season=season,
                home_team_id=home_id,
                away_team_id=away_id,
                kickoff_at=ko,
                status=status,
                source_name=source_name,
                external_match_id=f"{league_code}:{date_raw}:{home_raw}:{away_raw}",
                home_score=hs,
                away_score=asc,
                home_score_reg=home_reg,
                away_score_reg=away_reg,
                went_to_ot=went_to_ot,
                finished_at=fin_at,
                result_ingested_at=fin_at,
                conn=conn,
            )
            if any(value is not None for value in quarter_scores.values()):
                assignments = ", ".join(f"{column} = COALESCE(?, {column})" for column in quarter_scores)
                db.execute(
                    f"UPDATE matches SET {assignments} WHERE match_id = ?",
                    (*quarter_scores.values(), match_id),
                    conn=conn,
                )
            matches_upserted += 1

            close_ts = ko - timedelta(minutes=1)
            for mkt, sel, lv_col, odd_col in (
                ("moneyline", "home", None, "ml_home"),
                ("moneyline", "away", None, "ml_away"),
                ("spread", "home", "spread_line", "spread_home_odds"),
                ("spread", "away", "spread_line", "spread_away_odds"),
                ("totals", "over", "total_line", "over_odds"),
                ("totals", "under", "total_line", "under_odds"),
            ):
                odd_raw = (row.get(odd_col) or "").strip()
                if not odd_raw:
                    continue
                odd = float(odd_raw)
                lv = None
                if lv_col is not None:
                    lv_raw = (row.get(lv_col) or "").strip()
                    if not lv_raw:
                        continue
                    lv = float(lv_raw)
                    if mkt == "spread" and sel == "away":
                        lv = -lv
                if insert_odds_snapshot(
                    db,
                    match_id=match_id,
                    source_name=source_name,
                    bookmaker="pinnacle",
                    snapshot_kind="closing",
                    captured_at=close_ts,
                    market=mkt,
                    selection=sel,
                    line_value=lv,
                    decimal_odds=odd,
                    is_benchmark=True,
                    conn=conn,
                ):
                    odds_inserted += 1

    return {"matches_upserted": matches_upserted, "odds_inserted": odds_inserted}

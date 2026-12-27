"""Shared fixtures and synthetic multi-season dataset generators for tests."""

from __future__ import annotations

import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from predictor.config import AppConfig, load_config  # noqa: E402
from predictor.db import Database  # noqa: E402
from predictor.ingestion.base import insert_odds_snapshot, resolve_or_create_team, upsert_match  # noqa: E402


def make_test_env() -> tuple[Database, AppConfig]:
    cfg = load_config(ROOT / "config.yaml")
    db = Database("sqlite:///:memory:")
    db.init_schema()
    db.seed_leagues_from_config(cfg)
    return db, cfg


def seed_football_seasons(
    db: Database,
    *,
    league_code: str = "ES1",
    seasons: tuple[str, ...] = ("2022-23", "2023-24", "2024-25"),
    seed: int = 42,
) -> list[str]:
    rng = random.Random(seed)
    teams_raw = ["Real Madrid", "Barcelona", "Atletico", "Sevilla", "Valencia", "Betis"]
    strength = {
        "Real Madrid": 0.45,
        "Barcelona": 0.40,
        "Atletico": 0.25,
        "Sevilla": 0.0,
        "Valencia": -0.25,
        "Betis": -0.10,
    }
    team_ids = [
        resolve_or_create_team(db, league_code=league_code, source_name="test", raw_name=t)
        for t in teams_raw
    ]
    match_ids: list[str] = []
    for s_idx, season in enumerate(seasons):
        start_yr = int(season[:4])
        base_dt = datetime(start_yr, 8, 15, 18, 0, tzinfo=timezone.utc)
        md = 1
        day_offset = 0
        for i in range(len(teams_raw)):
            for j in range(len(teams_raw)):
                if i == j:
                    continue
                ko = base_dt + timedelta(days=day_offset)
                day_offset += 3
                if day_offset % 9 == 0:
                    md += 1
                lam = max(0.3, 1.45 + strength[teams_raw[i]] - 0.5 * strength[teams_raw[j]])
                mu = max(0.3, 1.15 + strength[teams_raw[j]] - 0.5 * strength[teams_raw[i]])
                hs = min(6, max(0, int(rng.expovariate(1.0 / lam))))
                asc = min(6, max(0, int(rng.expovariate(1.0 / mu))))
                mid = upsert_match(
                    db,
                    league_code=league_code,
                    season=season,
                    matchday=md,
                    home_team_id=team_ids[i],
                    away_team_id=team_ids[j],
                    kickoff_at=ko,
                    status="finished",
                    source_name="test",
                    external_match_id=f"test_{league_code}_{s_idx}_{i}_{j}",
                    home_score=hs,
                    away_score=asc,
                    home_score_reg=hs,
                    away_score_reg=asc,
                    finished_at=ko + timedelta(minutes=120),
                    result_ingested_at=ko + timedelta(minutes=125),
                )
                # Closing benchmark odds (should NEVER leak into odds_at_forecast)
                close_ts = ko - timedelta(minutes=1)
                insert_odds_snapshot(
                    db, match_id=mid, source_name="test", bookmaker="pinnacle",
                    snapshot_kind="closing", captured_at=close_ts,
                    market="1x2", selection="home", line_value=None, decimal_odds=2.10, is_benchmark=True,
                )
                insert_odds_snapshot(
                    db, match_id=mid, source_name="test", bookmaker="pinnacle",
                    snapshot_kind="closing", captured_at=close_ts,
                    market="1x2", selection="draw", line_value=None, decimal_odds=3.40, is_benchmark=True,
                )
                insert_odds_snapshot(
                    db, match_id=mid, source_name="test", bookmaker="pinnacle",
                    snapshot_kind="closing", captured_at=close_ts,
                    market="1x2", selection="away", line_value=None, decimal_odds=3.70, is_benchmark=True,
                )
                match_ids.append(mid)
    return match_ids


def seed_basketball_games(db: Database, *, league_code: str = "NBA", seed: int = 7) -> list[str]:
    rng = random.Random(seed)
    teams_raw = ["Celtics", "Nuggets", "Lakers", "Heat"]
    off = {"Celtics": 5.0, "Nuggets": 4.0, "Lakers": 0.0, "Heat": -2.0}
    team_ids = [
        resolve_or_create_team(db, league_code=league_code, source_name="test", raw_name=t)
        for t in teams_raw
    ]
    base_dt = datetime(2025, 11, 1, 23, 0, tzinfo=timezone.utc)
    mids: list[str] = []
    idx = 0
    for _round in range(3):
        for i in range(len(teams_raw)):
            for j in range(len(teams_raw)):
                if i == j:
                    continue
                ko = base_dt + timedelta(days=idx * 2)
                hs = int(round(115 + off[teams_raw[i]] + rng.gauss(0, 9)))
                asc = int(round(112 + off[teams_raw[j]] + rng.gauss(0, 9)))
                if hs == asc:
                    hs += 3
                    ot = True
                else:
                    ot = False
                mid = upsert_match(
                    db,
                    league_code=league_code,
                    season="2025-26",
                    home_team_id=team_ids[i],
                    away_team_id=team_ids[j],
                    kickoff_at=ko,
                    status="finished",
                    source_name="test",
                    external_match_id=f"nba_{idx}",
                    home_score=hs,
                    away_score=asc,
                    went_to_ot=ot,
                    finished_at=ko + timedelta(minutes=165),
                    result_ingested_at=ko + timedelta(minutes=170),
                )
                mids.append(mid)
                idx += 1
    return mids

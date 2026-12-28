"""Acceptance tests: DB schema, append-only triggers, NULL-safe uniqueness, pre-seeded registry."""

from __future__ import annotations

import sqlite3
import unittest
from datetime import datetime, timedelta, timezone

from tests.helpers import make_test_env, seed_football_seasons
from predictor.audit import log_audit_event, toggle_league
from predictor.ingestion.base import insert_odds_snapshot, upsert_match
from predictor.ingestion.team_news import add_team_news_event
from predictor.services.forecast_runner import run_live_forecasts


class TestSchemaAndImmutability(unittest.TestCase):
    def test_live_forecasts_store_separate_model_views(self) -> None:
        db, cfg = make_test_env()
        seed_football_seasons(db, seasons=("2024-25",))
        toggle_league(db, league_code="ES1", enabled=True, actor="test")
        teams = db.fetchall("SELECT team_id FROM teams WHERE league_code = 'ES1' LIMIT 2")
        kickoff = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)
        upsert_match(
            db,
            league_code="ES1",
            season="2026-27",
            home_team_id=teams[0]["team_id"],
            away_team_id=teams[1]["team_id"],
            kickoff_at=kickoff,
            status="scheduled",
            source_name="test",
            external_match_id="view_test_1",
        )
        run_live_forecasts(db, cfg, league_code="ES1", now_override=kickoff - timedelta(hours=3))

        versions = {
            row["model_version"]
            for row in db.fetchall("SELECT model_version FROM model_runs WHERE league_code = 'ES1'")
        }
        self.assertIn("2.0.0", versions)
        self.assertIn("2.0.0-last-5", versions)
        self.assertIn("2.0.0-last-10", versions)
        self.assertIn("2.0.0-opponent-reaction", versions)

    def test_pre_seeded_leagues_include_football_and_basketball(self) -> None:
        db, _cfg = make_test_env()
        rows = db.fetchall("SELECT league_code, sport_family, enabled FROM league_registry ORDER BY league_code")
        codes = {r["league_code"] for r in rows}
        self.assertEqual(codes, {"ES1", "E0", "D1", "I1", "F1", "NBA", "CBA"})
        self.assertTrue(all(not bool(r["enabled"]) for r in rows))

    def test_hockey_reserved_in_schema(self) -> None:
        db, cfg = make_test_env()
        db.execute(
            """
            INSERT INTO league_registry (
              league_code, name, sport_family, model_plugin, refit_mode, news_cutoff_min, config_hash
            ) VALUES ('KHL', 'KHL', 'hockey', 'hockey_future', 'rolling_days', 60, ?)
            """,
            (cfg.config_hash,),
        )
        row = db.fetchone("SELECT sport_family FROM league_registry WHERE league_code = 'KHL'")
        self.assertEqual(row["sport_family"], "hockey")

    def test_append_only_triggers_block_update_and_delete(self) -> None:
        db, cfg = make_test_env()
        seed_football_seasons(db, seasons=("2024-25",))
        toggle_league(db, league_code="ES1", enabled=True, actor="test")
        teams = db.fetchall("SELECT team_id FROM teams WHERE league_code = 'ES1' LIMIT 2")
        future_ko = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)
        mid = upsert_match(
            db, league_code="ES1", season="2026-27",
            home_team_id=teams[0]["team_id"], away_team_id=teams[1]["team_id"],
            kickoff_at=future_ko, status="scheduled", source_name="test", external_match_id="fut_1",
        )
        run_live_forecasts(db, cfg, league_code="ES1", now_override=future_ko - timedelta(hours=3))
        add_team_news_event(
            db, match_id=mid, team_id=teams[0]["team_id"],
            event_type="injury", effective_at=future_ko - timedelta(hours=2),
            attack_mult=0.95, actor="test",
        )
        log_audit_event(db, actor="test", action="manual_action", details={"k": "v"})

        for table, pk_col in (
            ("forecasts", "forecast_id"),
            ("audit_log", "audit_id"),
            ("team_news_events", "event_id"),
        ):
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(f"DELETE FROM {table}")
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute(f"UPDATE {table} SET {pk_col} = {pk_col}")

        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("UPDATE forecasts SET probability = 0.01")

    def test_odds_null_line_deduplication(self) -> None:
        db, _cfg = make_test_env()
        mids = seed_football_seasons(db, seasons=("2024-25",))
        ts = datetime(2024, 8, 15, 16, 0, tzinfo=timezone.utc)
        first = insert_odds_snapshot(
            db, match_id=mids[0], source_name="odds_api", bookmaker="pinnacle",
            snapshot_kind="forecast_time", captured_at=ts,
            market="1x2", selection="home", line_value=None, decimal_odds=2.05,
        )
        second = insert_odds_snapshot(
            db, match_id=mids[0], source_name="odds_api", bookmaker="pinnacle",
            snapshot_kind="forecast_time", captured_at=ts,
            market="1x2", selection="home", line_value=None, decimal_odds=2.05,
        )
        self.assertTrue(first)
        self.assertFalse(second)

    def test_live_generated_at_must_be_before_kickoff(self) -> None:
        db, cfg = make_test_env()
        seed_football_seasons(db, seasons=("2024-25",))
        toggle_league(db, league_code="ES1", enabled=True, actor="test")
        teams = db.fetchall("SELECT team_id FROM teams WHERE league_code = 'ES1' LIMIT 2")
        ko = datetime(2026, 12, 30, 20, 0, tzinfo=timezone.utc)
        upsert_match(
            db, league_code="ES1", season="2026-27",
            home_team_id=teams[0]["team_id"], away_team_id=teams[1]["team_id"],
            kickoff_at=ko, status="scheduled", source_name="test", external_match_id="fut_late",
        )
        res = run_live_forecasts(db, cfg, league_code="ES1", now_override=ko + timedelta(minutes=5))
        self.assertEqual(res["forecasts_inserted"], 0)
        self.assertEqual(res["status"], "no_upcoming_matches")


if __name__ == "__main__":
    unittest.main()

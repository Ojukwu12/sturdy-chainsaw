"""One-shot reset behavior for application data."""

from __future__ import annotations

import sqlite3
import unittest
from unittest.mock import patch

from tests.helpers import make_test_env, seed_football_seasons
from predictor.audit import log_audit_event


class TestDatabaseReset(unittest.TestCase):
    def test_reset_clears_all_app_rows_reseeds_leagues_and_restores_triggers(self) -> None:
        db, cfg = make_test_env()
        seed_football_seasons(db, seasons=("2024-25",))
        db.execute(
            """
            INSERT INTO api_quota_log (provider, endpoint, estimated_credits)
            VALUES ('test', '/test', 1)
            """
        )
        matches_before_reset = db.fetchone("SELECT COUNT(*) AS n FROM matches")
        if matches_before_reset is None:
            self.fail("matches count query returned no result")
        self.assertGreater(matches_before_reset["n"], 0)

        result = db.reset_app_data(cfg)
        application_tables = {
            row["name"]
            for row in db.fetchall(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }

        self.assertEqual(result["status"], "reset")
        self.assertEqual(set(result["rows_deleted"]), application_tables)
        self.assertGreater(result["rows_deleted"]["matches"], 0)
        self.assertEqual(result["leagues_seeded"], 7)
        for table in result["rows_deleted"]:
            table_count = db.fetchone(f"SELECT COUNT(*) AS n FROM {table}")
            if table_count is None:
                self.fail(f"count query returned no result for {table}")
            expected_count = 7 if table == "league_registry" else 0
            self.assertEqual(table_count["n"], expected_count)

        leagues = db.fetchall("SELECT league_code, config_hash FROM league_registry")
        self.assertEqual(len(leagues), 7)
        self.assertTrue(all(row["config_hash"] == cfg.config_hash for row in leagues))

        log_audit_event(db, actor="test", action="manual_action", details={"reset": "verified"})
        with self.assertRaises(sqlite3.IntegrityError):
            db.execute("DELETE FROM audit_log")

    def test_reset_failure_rolls_back_deleted_rows_and_trigger_changes(self) -> None:
        db, cfg = make_test_env()
        seed_football_seasons(db, seasons=("2024-25",))

        with patch.object(db, "_seed_leagues_from_config", side_effect=RuntimeError("test failure")):
            with self.assertRaisesRegex(RuntimeError, "test failure"):
                db.reset_app_data(cfg)

        matches = db.fetchone("SELECT COUNT(*) AS n FROM matches")
        if matches is None:
            self.fail("matches count query returned no result")
        self.assertGreater(matches["n"], 0)
        trigger = db.fetchone(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND name = 'trg_forecasts_no_delete'"
        )
        self.assertIsNotNone(trigger)


if __name__ == "__main__":
    unittest.main()

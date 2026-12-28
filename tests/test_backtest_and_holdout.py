"""Acceptance tests: byte-for-byte reproducibility, missing odds rule, one-shot holdout guard."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta

from tests.helpers import make_test_env, seed_football_seasons
from predictor.ingestion.base import insert_odds_snapshot
from predictor.services.backtest_runner import run_backtest


class TestBacktestAndHoldout(unittest.TestCase):
    def test_backtest_is_byte_for_byte_reproducible(self) -> None:
        db, cfg = make_test_env()
        seed_football_seasons(db, seasons=("2022-23", "2023-24", "2024-25"))
        r1 = run_backtest(db, cfg, league_code="ES1", run_kind="backtest", persist=True)
        r2 = run_backtest(db, cfg, league_code="ES1", run_kind="backtest", persist=False)
        self.assertEqual(r1["output_sha256"], r2["output_sha256"])
        self.assertGreater(r1["n_forecasts"], 0)
        # Backtest MUST write to separate backtest_forecasts table, never live forecasts
        live_count = db.fetchone("SELECT COUNT(*) AS n FROM forecasts")["n"]
        bt_count = db.fetchone("SELECT COUNT(*) AS n FROM backtest_forecasts")["n"]
        self.assertEqual(live_count, 0)
        self.assertEqual(bt_count, r1["n_forecasts"])
        # Missing forecast-time odds MUST be tagged missing_at_forecast, never closing odds
        bad = db.fetchone(
            "SELECT COUNT(*) AS n FROM backtest_forecasts WHERE odds_at_forecast IS NOT NULL"
        )["n"]
        self.assertEqual(bad, 0)
        missing = db.fetchone(
            "SELECT COUNT(*) AS n FROM backtest_forecasts WHERE price_status = 'missing_at_forecast'"
        )["n"]
        self.assertEqual(missing, r1["n_forecasts"])

    def test_holdout_one_shot_guard_and_override(self) -> None:
        db, cfg = make_test_env()
        seed_football_seasons(db, seasons=("2022-23", "2023-24", "2024-25"))
        first = run_backtest(db, cfg, league_code="ES1", run_kind="holdout", actor="tester")
        self.assertGreater(first["n_forecasts"], 0)
        self.assertEqual(
            db.fetchone("SELECT COUNT(*) AS n FROM holdout_run_locks")["n"],
            0,
        )

        with self.assertRaises(RuntimeError):
            run_backtest(db, cfg, league_code="ES1", run_kind="holdout", actor="tester")

        # Override succeeds and appends another audit_log row
        second = run_backtest(
            db, cfg, league_code="ES1", run_kind="holdout",
            allow_holdout_override=True, actor="tester",
        )
        self.assertEqual(first["output_sha256"], second["output_sha256"])
        evals = db.fetchall("SELECT * FROM audit_log WHERE action = 'holdout_eval'")
        self.assertEqual(len(evals), 2)

    def test_backtest_hash_serializes_datetime_odds_timestamps(self) -> None:
        db, cfg = make_test_env()
        seed_football_seasons(db, seasons=("2022-23", "2023-24", "2024-25"))
        target_matches = db.fetchall(
            "SELECT match_id, kickoff_at FROM matches WHERE league_code = ? AND season = ?",
            ("ES1", "2023-24"),
        )
        for match in target_matches:
            kickoff = datetime.fromisoformat(match["kickoff_at"].replace("Z", "+00:00"))
            insert_odds_snapshot(
                db,
                match_id=match["match_id"],
                source_name="test",
                bookmaker="pinnacle",
                snapshot_kind="forecast_time",
                captured_at=kickoff - timedelta(minutes=120),
                market="1x2",
                selection="home",
                line_value=None,
                decimal_odds=2.1,
            )

        first = run_backtest(db, cfg, league_code="ES1", persist=True)
        second = run_backtest(db, cfg, league_code="ES1", persist=False)

        self.assertGreater(first["n_forecasts"], 0)
        self.assertEqual(first["output_sha256"], second["output_sha256"])
        odds_rows = db.fetchone(
            "SELECT COUNT(*) AS n FROM backtest_forecasts WHERE odds_timestamp IS NOT NULL"
        )
        if odds_rows is None:
            self.fail("odds timestamp count query returned no result")
        self.assertGreater(odds_rows["n"], 0)


if __name__ == "__main__":
    unittest.main()

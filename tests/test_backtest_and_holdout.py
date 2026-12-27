"""Acceptance tests: byte-for-byte reproducibility, missing odds rule, one-shot holdout guard."""

from __future__ import annotations

import unittest

from tests.helpers import make_test_env, seed_football_seasons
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


if __name__ == "__main__":
    unittest.main()

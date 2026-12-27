"""Acceptance tests: vig removal, quarter-line/push settlement, and proper scoring rules."""

from __future__ import annotations

import unittest

from predictor.scoring.engine import brier_component, log_loss_component, rps_1x2
from predictor.scoring.settlement import settle_selection
from predictor.scoring.vig import remove_vig


class TestVigAndSettlement(unittest.TestCase):
    def test_all_vig_methods_sum_to_one(self) -> None:
        for odds in ([1.91, 1.91], [1.75, 3.80, 4.90], [1.45, 2.75]):
            for method in ("proportional", "power", "shin"):
                probs = remove_vig(odds, method)
                self.assertAlmostEqual(sum(probs), 1.0, places=8)
                self.assertTrue(all(0.0 < p < 1.0 for p in probs))

    def test_asian_handicap_and_quarter_line_settlement(self) -> None:
        # AH -0.25 on home: draw = half_loss (0.25), 1-0 = win (1.0), 0-1 = loss (0.0)
        self.assertEqual(settle_selection(market="asian_handicap", selection="home", line_value=-0.25, home_score=1, away_score=1).status, "half_loss")
        self.assertAlmostEqual(settle_selection(market="asian_handicap", selection="home", line_value=-0.25, home_score=1, away_score=1).outcome_realized, 0.25)
        self.assertEqual(settle_selection(market="asian_handicap", selection="home", line_value=-0.25, home_score=2, away_score=1).status, "win")
        # AH -0.75 on home: win by 1 = half_win (0.75)
        self.assertEqual(settle_selection(market="asian_handicap", selection="home", line_value=-0.75, home_score=2, away_score=1).status, "half_win")
        self.assertAlmostEqual(settle_selection(market="asian_handicap", selection="home", line_value=-0.75, home_score=2, away_score=1).outcome_realized, 0.75)
        # AH 0.0 draw = push (outcome_realized is None)
        res_push = settle_selection(market="asian_handicap", selection="home", line_value=0.0, home_score=1, away_score=1)
        self.assertEqual(res_push.status, "push")
        self.assertIsNone(res_push.outcome_realized)
        # Total 2.25 over: 2 goals = half_loss
        self.assertEqual(settle_selection(market="totals", selection="over", line_value=2.25, home_score=1, away_score=1).status, "half_loss")
        # Void postponed match
        self.assertEqual(settle_selection(market="1x2", selection="home", line_value=None, home_score=None, away_score=None, match_status="postponed").status, "void")

    def test_proper_scoring_rules(self) -> None:
        self.assertAlmostEqual(brier_component(0.7, 1.0), 0.09, places=8)
        self.assertGreater(log_loss_component(0.1, 1.0), log_loss_component(0.9, 1.0))
        self.assertAlmostEqual(rps_1x2((1.0, 0.0, 0.0), (1, 0, 0)), 0.0, places=8)
        self.assertGreater(rps_1x2((0.0, 0.0, 1.0), (1, 0, 0)), rps_1x2((0.0, 1.0, 0.0), (1, 0, 0)))


if __name__ == "__main__":
    unittest.main()

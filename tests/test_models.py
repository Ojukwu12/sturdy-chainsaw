"""Acceptance tests: Dixon-Coles grid invariant, market derivation, basketball MC determinism."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from tests.helpers import make_test_env, seed_basketball_games, seed_football_seasons
from predictor.as_of import TeamNewsAdjustment, get_finished_matches_as_of
from predictor.models.basketball_rating_sim import BasketballRatingSimPlugin
from predictor.models.football_dixon_coles import FootballDixonColesPlugin, build_scoreline_grid


class TestSportPlugins(unittest.TestCase):
    def test_dixon_coles_grid_sum_within_1e6_and_tau_guard(self) -> None:
        for lam, mu, rho in ((1.4, 1.1, -0.10), (0.6, 0.5, -0.35), (2.8, 2.5, 0.35)):
            grid = build_scoreline_grid(lam, mu, rho, max_goals=12)
            total = sum(sum(r) for r in grid)
            self.assertLessEqual(abs(total - 1.0), 1e-6)
            for row in grid:
                for p in row:
                    self.assertGreaterEqual(p, 0.0)

    def test_dixon_coles_fit_and_market_consistency(self) -> None:
        db, cfg = make_test_env()
        seed_football_seasons(db, seasons=("2023-24", "2024-25"))
        cutoff = datetime(2025, 8, 1, 0, 0, tzinfo=timezone.utc)
        training = get_finished_matches_as_of(db, league_code="ES1", as_of_cutoff=cutoff)
        plugin = FootballDixonColesPlugin()
        sport_cfg = cfg.sport("football")
        model = plugin.fit(training, as_of_cutoff=cutoff, sport_config=sport_cfg)
        self.assertGreater(model.n_training_matches, 20)

        teams = db.fetchall("SELECT team_id FROM teams WHERE league_code = 'ES1' LIMIT 2")
        match = {"match_id": "m1", "home_team_id": teams[0]["team_id"], "away_team_id": teams[1]["team_id"]}
        preds, drivers = plugin.predict_match(model, match=match, sport_config=sport_cfg)
        self.assertLessEqual(abs(drivers["grid_sum"] - 1.0), 1e-6)

        p1x2 = {p.selection: p.probability for p in preds if p.market == "1x2"}
        self.assertAlmostEqual(sum(p1x2.values()), 1.0, places=6)

        # Team news attack reduction must reduce lambda_home strictly
        preds_adj, drivers_adj = plugin.predict_match(
            model, match=match, sport_config=sport_cfg,
            home_news=TeamNewsAdjustment(attack_mult=0.80, defense_mult=1.0, event_count=1, event_ids=(1,)),
        )
        self.assertLess(drivers_adj["lambda_home"], drivers["lambda_home"])
        self.assertTrue(preds_adj)

        stats_training = [
            {
                **row,
                "home_half_score": int(row["home_score"]) // 2,
                "away_half_score": int(row["away_score"]) // 2,
                "home_corners": 5,
                "away_corners": 4,
            }
            for row in training
        ]
        stats_config = {**sport_cfg, "min_period_matches": 1}
        stats_model = plugin.fit(stats_training, as_of_cutoff=cutoff, sport_config=stats_config)
        stats_preds, _ = plugin.predict_match(stats_model, match=match, sport_config=stats_config)
        stats_markets = {prediction.market for prediction in stats_preds}
        self.assertIn("first_half_totals", stats_markets)
        self.assertIn("second_half_totals", stats_markets)
        self.assertIn("corners_totals", stats_markets)

    def test_basketball_mc_determinism_and_ot(self) -> None:
        db, cfg = make_test_env()
        seed_basketball_games(db)
        cutoff = datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc)
        training = get_finished_matches_as_of(
            db, league_code="NBA", as_of_cutoff=cutoff, match_duration_buffer_min=240
        )
        plugin = BasketballRatingSimPlugin()
        sport_cfg = dict(cfg.sport("basketball"))
        sport_cfg["mc_simulations"] = 1000
        model = plugin.fit(training, as_of_cutoff=cutoff, sport_config=sport_cfg)
        teams = db.fetchall("SELECT team_id FROM teams WHERE league_code = 'NBA' LIMIT 2")
        match = {"match_id": "nba_m1", "home_team_id": teams[0]["team_id"], "away_team_id": teams[1]["team_id"]}

        p1, d1 = plugin.predict_match(model, match=match, sport_config=sport_cfg, seed=12345)
        p2, d2 = plugin.predict_match(model, match=match, sport_config=sport_cfg, seed=12345)
        self.assertEqual(d1, d2)
        self.assertEqual([x.probability for x in p1], [x.probability for x in p2])

        ml = {x.selection: x.probability for x in p1 if x.market == "moneyline"}
        self.assertAlmostEqual(ml["home"] + ml["away"], 1.0, places=6)
        self.assertFalse(any(x.market.startswith("quarter_") for x in p1))
        self.assertGreaterEqual(d1["ot_rate"], 0.0)

        period_training = []
        for row in training:
            item = dict(row)
            for side in ("home", "away"):
                score = int(row[f"{side}_score"])
                quarter, remainder = divmod(score, 4)
                for q in range(1, 5):
                    item[f"{side}_q{q}_score"] = quarter + (1 if q <= remainder else 0)
            period_training.append(item)
        period_cfg = {**sport_cfg, "min_period_matches": 1}
        period_model = plugin.fit(period_training, as_of_cutoff=cutoff, sport_config=period_cfg)
        period_preds, _ = plugin.predict_match(period_model, match=match, sport_config=period_cfg, seed=12345)
        q1_ml = {p.selection: p.probability for p in period_preds if p.market == "quarter_1_moneyline"}
        self.assertAlmostEqual(sum(q1_ml.values()), 1.0, places=6)
        self.assertTrue(any(p.market == "quarter_4_totals" for p in period_preds))

if __name__ == "__main__":
    unittest.main()

"""Recommendation ranking and calibration-report regression tests."""

from __future__ import annotations

import unittest
from pathlib import Path
from typing import Any, Sequence

from predictor.config import load_config
from predictor.db import Database
from predictor.scoring.engine import compute_calibration_summary, log_loss_component
from predictor.web.app import (
    _build_model_recommendation,
    _build_pick_slots,
    _build_recommendations,
    _kelly_fraction,
    _model_view_clause,
    _recommendation_edge,
)


class RowsDatabase(Database):
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows

    def fetchall(
        self,
        sql: str,
        params: Sequence[Any] = (),
        conn: Any | None = None,
    ) -> list[dict[str, Any]]:
        return self.rows


class TestRecommendationRanking(unittest.TestCase):
    def test_model_view_clauses_use_only_bound_like_patterns(self) -> None:
        expected_parameters = {
            "full-season": ("%-last-5", "%-last-10", "%-opponent-reaction"),
            "last-5": ("%-last-5",),
            "last-10": ("%-last-10",),
            "opponent-reaction": ("%-opponent-reaction",),
        }
        for model_view, expected in expected_parameters.items():
            with self.subTest(model_view=model_view):
                sql, params = _model_view_clause("f", model_view)
                self.assertNotIn("%", sql)
                self.assertEqual(sql.count("?"), len(params))
                self.assertEqual(params, expected)

    def test_model_recommendation_prefers_positive_value_over_high_probability(self) -> None:
        rows = [
            {
                "forecast_id": "favorite",
                "market": "moneyline",
                "selection": "home",
                "probability": 0.80,
                "odds_at_forecast": 1.20,
                "market_removed_probability": 0.85,
            },
            {
                "forecast_id": "value",
                "market": "totals",
                "selection": "over",
                "line_value": 2.5,
                "probability": 0.45,
                "odds_at_forecast": 3.0,
                "market_removed_probability": 0.35,
            },
        ]

        recommendation = _build_model_recommendation(
            rows,
            calibration_counts={"moneyline": 100, "totals": 50},
            minimum_calibration_samples=50,
        )

        self.assertEqual(recommendation["status"], "recommended")
        self.assertEqual(recommendation["candidate"]["forecast_id"], "value")
        self.assertAlmostEqual(recommendation["candidate"]["expected_return"], 0.35)

    def test_model_recommendation_remains_provisional_below_calibration_gate(self) -> None:
        row = {
            "forecast_id": "value",
            "market": "totals",
            "selection": "over",
            "probability": 0.45,
            "odds_at_forecast": 3.0,
            "market_removed_probability": 0.35,
        }
        recommendation = _build_model_recommendation(
            [row],
            calibration_counts={"totals": 49},
            minimum_calibration_samples=50,
        )

        self.assertEqual(recommendation["status"], "insufficient_calibration")

    def test_pick_slots_are_empty_without_positive_gap(self) -> None:
        rows = [
            {
                "forecast_id": "m1-home",
                "match_id": "m1",
                "selection": "home",
                "probability": 0.70,
                "odds_at_forecast": 1.50,
                "market_removed_probability": 0.75,
            }
        ]
        config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        slots = _build_pick_slots(rows, config.raw["recommendations"])
        self.assertTrue(all(value is None for value in slots.values()))

    def test_selection_cannot_fill_two_pick_slots(self) -> None:
        row = {
            "forecast_id": "m1-home",
            "match_id": "m1",
            "selection": "home",
            "probability": 0.70,
            "odds_at_forecast": 1.80,
            "market_removed_probability": 0.60,
        }
        config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        slots = _build_pick_slots([row], config.raw["recommendations"])
        selections = [
            slot["selection"] for slot in slots.values() if slot is not None
        ]
        self.assertEqual(selections, ["home"])

    def test_pick_slot_threshold_edits_change_output(self) -> None:
        row = {
            "forecast_id": "m1-home",
            "match_id": "m1",
            "selection": "home",
            "probability": 0.70,
            "odds_at_forecast": 1.80,
            "market_removed_probability": 0.60,
        }
        config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        original = dict(config.raw["recommendations"]["pick_slots"])
        original_slots = _build_pick_slots([row], config.raw["recommendations"])
        changed = dict(config.raw["recommendations"])
        changed["pick_slots"] = {
            "low_risk": {"max_odds": 1.79, "min_probability": 0.71},
            "high_risk_high_probability": {
                "min_odds": 1.80,
                "max_odds": 2.80,
                "min_probability": 0.45,
            },
            "high_risk_low_probability": {"min_odds": 4.0, "max_probability": 0.25},
        }
        changed_slots = _build_pick_slots([row], changed)
        self.assertIsNotNone(original_slots["low_risk"])
        self.assertIsNone(changed_slots["low_risk"])

    def test_kelly_rank_reduces_raw_longshot_edge_dominance(self) -> None:
        longshot = {"probability": 0.15, "market_removed_probability": 0.10}
        favorite = {"probability": 0.55, "market_removed_probability": 0.45}

        longshot_edge = _recommendation_edge(longshot, 10.0)
        favorite_edge = _recommendation_edge(favorite, 2.0)
        longshot_kelly = _kelly_fraction(longshot, 10.0)
        favorite_kelly = _kelly_fraction(favorite, 2.0)
        assert longshot_edge is not None and favorite_edge is not None
        assert longshot_kelly is not None and favorite_kelly is not None

        self.assertAlmostEqual(longshot_edge, 0.05)
        self.assertAlmostEqual(favorite_edge, 0.10)
        self.assertLess(longshot_kelly, favorite_kelly)

    def test_expected_edge_accounts_for_partial_outcomes_and_pushes(self) -> None:
        row = {
            "probability": 0.5,
            "market_removed_probability": 0.45,
            "prob_win": 0.3,
            "prob_half_win": 0.2,
            "prob_push": 0.1,
            "prob_half_loss": 0.1,
            "prob_loss": 0.3,
        }
        edge = _recommendation_edge(row, 2.0)
        assert edge is not None
        self.assertAlmostEqual(edge, 0.05)

    def test_model_pick_rank_is_probability_not_edge(self) -> None:
        rows = [
            {
                "forecast_id": "longshot",
                "league_code": "ES1",
                "market": "1x2",
                "match_id": "m1",
                "selection": "away",
                "probability": 0.05,
                "odds_at_forecast": 30.0,
                "market_removed_probability": 0.03,
                "kickoff_at": "2026-12-30T18:00:00Z",
                "price_status": "captured",
            },
            {
                "forecast_id": "favorite",
                "league_code": "ES1",
                "market": "1x2",
                "match_id": "m2",
                "selection": "home",
                "probability": 0.60,
                "odds_at_forecast": 1.9,
                "market_removed_probability": 0.52,
                "kickoff_at": "2026-12-30T20:00:00Z",
                "price_status": "captured",
            },
        ]
        config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        recommendations = _build_recommendations(rows, config.raw["recommendations"], limit=200)
        model_picks = [item for item in recommendations if item["recommendation_type"] == "model_pick"]
        self.assertEqual(model_picks[0]["forecast_id"], "favorite")

    def test_recommendations_include_top_three_and_hail_marys_per_market(self) -> None:
        config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
        rows: list[dict[str, Any]] = []
        market_probabilities = {
            "asian_handicap": (0.72, 0.68, 0.62, 0.18, 0.16, 0.14, 0.12),
            "spread": (0.76, 0.66, 0.60, 0.19, 0.17, 0.15, 0.13),
        }
        for market, probabilities in market_probabilities.items():
            for index, probability in enumerate(probabilities):
                rows.append(
                    {
                        "forecast_id": f"{market}-{index}",
                        "league_code": "NBA",
                        "market": market,
                        "match_id": f"match-{market}-{index}",
                        "selection": "home",
                        "probability": probability,
                        "odds_at_forecast": 10.0 if probability <= 0.20 else 1.8,
                        "market_removed_probability": probability - 0.06 if probability <= 0.20 else 0.50,
                        "kickoff_at": f"2026-12-{index + 1:02d}T18:00:00Z",
                        "price_status": "captured",
                    }
                )

        recommendations = _build_recommendations(
            rows,
            config.raw["recommendations"],
            limit=200,
        )

        self.assertEqual(len(recommendations), 12)
        self.assertEqual(len({item["forecast_id"] for item in recommendations}), 12)
        for market in market_probabilities:
            market_picks = [item for item in recommendations if item["market"] == market]
            model_picks = [
                item for item in market_picks if item["recommendation_type"] == "model_pick"
            ]
            hail_marys = [
                item for item in market_picks if item["recommendation_type"] == "longshot"
            ]
            self.assertEqual([item["probability"] for item in model_picks], sorted(
                market_probabilities[market][:3], reverse=True
            ))
            self.assertEqual(len(hail_marys), 3)
            self.assertTrue(all(item["probability"] <= 0.20 for item in hail_marys))


class TestCalibrationSummary(unittest.TestCase):
    def setUp(self) -> None:
        self.config = load_config(Path(__file__).resolve().parents[1] / "config.yaml")

    def test_calibration_bins_are_lower_inclusive_upper_exclusive_and_include_one(self) -> None:
        rows = []
        for index, probability in enumerate((0.50, 0.55, 1.0)):
            rows.append(
                {
                    "probability": probability,
                    "market": "moneyline",
                    "league_code": "NBA",
                    "match_id": f"m{index}",
                    "price_status": "captured",
                    "outcome_realized": 1.0,
                    "settlement_status": "win",
                    "brier_component": (probability - 1.0) ** 2,
                    "log_loss_component": log_loss_component(probability, 1.0),
                    "rps_component": None,
                    "fair_prob_primary": 0.5,
                    "clv_odds_ratio": None,
                    "clv_fair_edge": None,
                }
            )
        result = compute_calibration_summary(RowsDatabase(rows), self.config)
        bins = {band["bin"]: band for band in result["bands"]}

        self.assertEqual(bins["[0.50, 0.55)"]["n"], 1)
        self.assertEqual(bins["[0.55, 0.60)"]["n"], 1)
        self.assertEqual(bins["[0.90, 1.00]"]["n"], 1)
        self.assertEqual(sum(band["n"] for band in result["bands"]), len(rows))

    def test_log_loss_market_benchmark_is_reported(self) -> None:
        row = {
            "probability": 0.6,
            "market": "moneyline",
            "league_code": "NBA",
            "match_id": "m1",
            "price_status": "captured",
            "outcome_realized": 1.0,
            "settlement_status": "win",
            "brier_component": 0.16,
            "log_loss_component": log_loss_component(0.6, 1.0),
            "rps_component": None,
            "fair_prob_primary": 0.5,
            "clv_odds_ratio": None,
            "clv_fair_edge": None,
        }
        result = compute_calibration_summary(RowsDatabase([row]), self.config)

        self.assertAlmostEqual(
            result["benchmark_log_loss"],
            round(log_loss_component(0.5, 1.0), 5),
        )
        self.assertFalse(result["edge_claim_eligible"])
        self.assertIn("too_few_matches_with_clv", result["edge_claim_reasons"])

    def test_edge_gate_requires_significant_match_level_clv(self) -> None:
        rows = [
            {
                "probability": 0.6,
                "market": "moneyline",
                "league_code": "NBA",
                "match_id": f"m{index}",
                "price_status": "captured",
                "outcome_realized": 1.0,
                "settlement_status": "win",
                "brier_component": 0.16,
                "log_loss_component": log_loss_component(0.6, 1.0),
                "rps_component": None,
                "fair_prob_primary": 0.5,
                "clv_odds_ratio": 1.05 if index % 2 else 1.15,
                "clv_fair_edge": 0.1,
            }
            for index in range(1000)
        ]
        result = compute_calibration_summary(RowsDatabase(rows), self.config)

        self.assertTrue(result["edge_claim_eligible"])
        self.assertEqual(result["n_matches_with_clv"], 1000)
        clv_ci = result["clv_odds_ratio_ci95"]
        assert clv_ci is not None
        self.assertGreater(clv_ci["lower"], 1.0)

    def test_win_rate_and_mean_outcome_are_reported_for_live_and_backtest(self) -> None:
        rows = [
            {
                "probability": 0.55,
                "market": "spread",
                "league_code": "NBA",
                "match_id": f"m{index}",
                "price_status": "captured",
                "outcome_realized": outcome,
                "settlement_status": status,
                "brier_component": 0.1,
                "log_loss_component": 0.5,
                "rps_component": None,
                "fair_prob_primary": None,
                "clv_odds_ratio": None,
                "clv_fair_edge": None,
            }
            for index, (status, outcome) in enumerate(
                (("win", 1.0), ("half_win", 0.75), ("loss", 0.0))
            )
        ]

        for table in ("forecasts", "backtest_forecasts"):
            result = compute_calibration_summary(RowsDatabase(rows), self.config, table=table)
            band = next(b for b in result["bands"] if b["bin"] == "[0.55, 0.60)")

            self.assertEqual(result["source_table"], table)
            self.assertEqual(band["n"], 3)
            self.assertEqual(band["full_wins"], 1)
            self.assertEqual(band["win_rate"], 0.3333)
            self.assertEqual(band["hit_rate"], 0.5833)


if __name__ == "__main__":
    unittest.main()

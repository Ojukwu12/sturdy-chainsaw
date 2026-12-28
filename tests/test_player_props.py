from __future__ import annotations

import unittest
from datetime import datetime, timezone

from predictor.models.player_props import project_player_market


def history(values: list[int], *, start_day: int = 1) -> list[dict[str, object]]:
    return [
        {
            "game_id": f"game-{index}",
            "game_datetime_est": f"2026-11-{start_day + index - 1:02d} 19:00:00",
            "player_name": "Test Player",
            "num_minutes": 30,
            "points": value,
            "rebounds_total": value,
            "assists": value,
            "steals": value,
            "blocks": value,
        }
        for index, value in enumerate(values, start=1)
    ]


class TestPlayerProps(unittest.TestCase):
    cutoff = datetime(2026, 11, 20, 5, 0, tzinfo=timezone.utc)

    def test_uses_only_games_strictly_before_cutoff(self) -> None:
        rows = history([10, 20, 30], start_day=18)
        rows[-1]["game_datetime_est"] = "2026-11-20 00:00:00"
        projection = project_player_market(
            rows,
            player_id="player-1",
            market="points",
            as_of_cutoff=self.cutoff,
            line_value=15.5,
            minimum_games=2,
        )
        self.assertEqual(projection.training_games, 2)
        self.assertEqual(projection.history_end, "2026-11-20T00:00:00Z")

    def test_returns_smoothed_probabilities_and_weighted_projection(self) -> None:
        projection = project_player_market(
            history([10, 20, 30, 40, 50]),
            player_id="player-1",
            market="points",
            as_of_cutoff=self.cutoff,
            line_value=30.0,
            minimum_games=5,
        )
        self.assertEqual(projection.status, "unvalidated")
        self.assertEqual(projection.training_games, 5)
        self.assertIsNotNone(projection.projected_value)
        probabilities = (
            projection.probability_over
            + projection.probability_under
            + projection.probability_push
        )
        self.assertAlmostEqual(probabilities, 1.0)
        self.assertGreater(projection.probability_push, 0.0)

    def test_returns_insufficient_data_without_success_shaped_probabilities(self) -> None:
        projection = project_player_market(
            history([4, 8, 12]),
            player_id="player-1",
            market="assists",
            as_of_cutoff=self.cutoff,
            line_value=8.5,
        )
        self.assertEqual(projection.status, "insufficient_data")
        self.assertIsNone(projection.projected_value)
        self.assertIsNone(projection.probability_over)
        self.assertIsNone(projection.probability_under)

    def test_rejects_unknown_markets_and_naive_cutoffs(self) -> None:
        with self.assertRaisesRegex(ValueError, "Unsupported player market"):
            project_player_market(
                history([4, 8, 12, 16, 20]),
                player_id="player-1",
                market="pra",
                as_of_cutoff=self.cutoff,
            )
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            project_player_market(
                history([4, 8, 12, 16, 20]),
                player_id="player-1",
                market="points",
                as_of_cutoff=datetime(2026, 11, 20),
            )


if __name__ == "__main__":
    unittest.main()

"""Streaming validation and append-only storage for Kaggle player-game data."""

from __future__ import annotations

import sqlite3
import unittest
from io import StringIO

from tests.helpers import make_test_env
from predictor.ingestion.player_statistics import ingest_player_statistics_csv

HEADERS = (
    "personId,gameId,playerteamId,opponentteamId,gameDateTimeEst,gameType,"
    "numMinutes,points,assists,blocks,steals,fieldGoalsAttempted,fieldGoalsMade,"
    "fieldGoalsPercentage,threePointersAttempted,threePointersMade,"
    "threePointersPercentage,freeThrowsAttempted,freeThrowsMade,"
    "freeThrowsPercentage,reboundsDefensive,reboundsOffensive,reboundsTotal,"
    "foulsPersonal,turnovers,plusMinusPoints"
)


def csv_text(row: str) -> StringIO:
    return StringIO(f"{HEADERS}\n{row}\n")


class TestPlayerStatisticsIngestion(unittest.TestCase):
    def setUp(self) -> None:
        self.db, self.cfg = make_test_env()

    def test_import_is_streamed_idempotent_and_keeps_source_timestamp(self) -> None:
        text = (
            "123,game-1,1610612746,1610612763,2026-12-26 22:30:00,"
            "Regular Season,18.25,4,2,0,0,4,1,0.25,2,1,0.5,2,1,0.5,1,1,2,3,2,-13"
        )
        first = ingest_player_statistics_csv(
            self.db,
            league_code="NBA",
            csv_file=csv_text(text),
            batch_size=1,
        )
        second = ingest_player_statistics_csv(
            self.db,
            league_code="NBA",
            csv_file=csv_text(text),
        )
        stored = self.db.fetchone(
            """
            SELECT person_id, game_id, game_datetime_est, num_minutes, points, player_name
            FROM player_game_statistics
            """
        )
        if stored is None:
            self.fail("imported player-game row was not stored")

        self.assertEqual(first, {"rows_read": 1, "inserted": 1, "existing_skipped": 0})
        self.assertEqual(second, {"rows_read": 1, "inserted": 0, "existing_skipped": 1})
        self.assertEqual(stored["game_datetime_est"], "2026-12-26 22:30:00")
        self.assertEqual(stored["person_id"], "123")
        self.assertEqual(stored["points"], 4)
        self.assertIsNone(stored["player_name"])

    def test_import_preserves_optional_source_player_name(self) -> None:
        headers = f"firstName,lastName,{HEADERS}"
        row = (
            "A'ja,Wilson,123,game-1,1610612746,1610612763,2026-12-26 22:30:00,"
            "Regular Season,18.25,4,2,0,0,4,1,0.25,2,1,0.5,2,1,0.5,1,1,2,3,2,-13"
        )
        ingest_player_statistics_csv(
            self.db,
            league_code="NBA",
            csv_file=StringIO(f"{headers}\n{row}\n"),
        )
        stored = self.db.fetchone("SELECT player_name FROM player_game_statistics")
        self.assertEqual(stored["player_name"], "A'ja Wilson")

    def test_missing_required_column_fails_before_import(self) -> None:
        with self.assertRaisesRegex(ValueError, "missing required columns: points"):
            ingest_player_statistics_csv(
                self.db,
                league_code="NBA",
                csv_file=StringIO(HEADERS.replace(",points", "") + "\n"),
            )

    def test_import_rejects_non_basketball_league(self) -> None:
        with self.assertRaisesRegex(ValueError, "only be imported for basketball"):
            ingest_player_statistics_csv(
                self.db,
                league_code="ES1",
                csv_file=StringIO(HEADERS + "\n"),
            )

    def test_invalid_nonfinite_stat_rolls_back_import(self) -> None:
        row = (
            "123,game-1,1610612746,1610612763,2026-12-26 22:30:00,"
            "Regular Season,18.25,NaN,2,0,0,4,1,0.25,2,1,0.5,2,1,0.5,1,1,2,3,2,-13"
        )
        with self.assertRaisesRegex(ValueError, "points must be finite"):
            ingest_player_statistics_csv(
                self.db,
                league_code="NBA",
                csv_file=csv_text(row),
            )
        count_row = self.db.fetchone("SELECT COUNT(*) AS n FROM player_game_statistics")
        if count_row is None:
            self.fail("player-stat row count query returned no result")
        count = count_row["n"]
        self.assertEqual(count, 0)

    def test_player_game_rows_are_append_only(self) -> None:
        row = (
            "123,game-1,1610612746,1610612763,2026-12-26 22:30:00,"
            "Regular Season,18.25,4,2,0,0,4,1,0.25,2,1,0.5,2,1,0.5,1,1,2,3,2,-13"
        )
        ingest_player_statistics_csv(self.db, league_code="NBA", csv_file=csv_text(row))

        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM player_game_statistics")


if __name__ == "__main__":
    unittest.main()

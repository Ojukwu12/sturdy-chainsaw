"""Read-only holdout readiness and completed-season classification tests."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone

from tests.helpers import make_test_env, seed_football_seasons
from predictor.audit import claim_holdout_run, log_audit_event, release_holdout_run
from predictor.ingestion.base import resolve_or_create_team, upsert_match
from predictor.services.backtest_runner import get_season_readiness
from predictor.services.holdout_readiness import check_holdout_readiness


class TestHoldoutReadiness(unittest.TestCase):
    def setUp(self) -> None:
        self.db, self.cfg = make_test_env()

    def tearDown(self) -> None:
        self.db.close()

    def test_ready_report_runs_non_persistent_preflight_for_complete_season(self) -> None:
        seed_football_seasons(
            self.db,
            league_code="E0",
            seasons=("2021-22", "2022-23", "2023-24", "2024-25"),
        )
        before = self.db.fetchone("SELECT COUNT(*) AS n FROM model_runs")["n"]

        report = check_holdout_readiness(self.db, self.cfg, league_code="E0")

        self.assertTrue(report["can_run"])
        self.assertEqual(report["target_seasons"], ["2024-25"])
        self.assertGreater(report["n_matches"], 0)
        self.assertGreater(report["n_forecasts"], 0)
        self.assertEqual(report["n_forecasts_with_odds"], 0)
        self.assertTrue(report["warnings"])
        self.assertEqual(self.db.fetchone("SELECT COUNT(*) AS n FROM model_runs")["n"], before)
        self.assertEqual(
            self.db.fetchone("SELECT COUNT(*) AS n FROM audit_log WHERE action = 'holdout_eval'")["n"],
            0,
        )

    def test_incomplete_latest_season_does_not_become_holdout(self) -> None:
        seed_football_seasons(
            self.db,
            league_code="E0",
            seasons=("2021-22", "2022-23", "2023-24", "2024-25"),
        )
        home_id = resolve_or_create_team(
            self.db, league_code="E0", source_name="test", raw_name="Real Madrid"
        )
        away_id = resolve_or_create_team(
            self.db, league_code="E0", source_name="test", raw_name="Barcelona"
        )
        upsert_match(
            self.db,
            league_code="E0",
            season="2025-26",
            home_team_id=home_id,
            away_team_id=away_id,
            kickoff_at=datetime(2025, 8, 15, tzinfo=timezone.utc),
            status="scheduled",
            source_name="test",
            external_match_id="open-current-season-fixture",
        )

        report = check_holdout_readiness(self.db, self.cfg, league_code="E0")

        self.assertTrue(report["can_run"])
        self.assertEqual(report["target_seasons"], ["2024-25"])
        current = next(row for row in report["season_readiness"] if row["season"] == "2025-26")
        self.assertFalse(current["complete"])
        self.assertEqual(current["open_matches"], 1)

    def test_finished_but_partial_import_fails_coverage_rule(self) -> None:
        seed_football_seasons(
            self.db,
            league_code="E0",
            seasons=("2021-22", "2022-23", "2023-24", "2024-25"),
        )
        home_id = resolve_or_create_team(
            self.db, league_code="E0", source_name="test", raw_name="Real Madrid"
        )
        away_id = resolve_or_create_team(
            self.db, league_code="E0", source_name="test", raw_name="Barcelona"
        )
        upsert_match(
            self.db,
            league_code="E0",
            season="2025-26",
            home_team_id=home_id,
            away_team_id=away_id,
            kickoff_at=datetime(2025, 8, 15, tzinfo=timezone.utc),
            status="finished",
            source_name="test",
            external_match_id="partial-import-result",
            home_score=1,
            away_score=0,
        )

        seasons = get_season_readiness(
            self.db,
            league_code="E0",
            minimum_match_ratio=0.8,
        )
        partial = next(row for row in seasons if row["season"] == "2025-26")
        self.assertFalse(partial["complete"])
        self.assertIn("below", partial["reasons"][0])

    def test_existing_holdout_audit_blocks_matching_configuration(self) -> None:
        seed_football_seasons(
            self.db,
            league_code="E0",
            seasons=("2021-22", "2022-23", "2023-24", "2024-25"),
        )
        log_audit_event(
            self.db,
            actor="test",
            action="holdout_eval",
            league_code="E0",
            new_hash=self.cfg.config_hash,
            details={"run_id": "already-evaluated"},
        )

        report = check_holdout_readiness(self.db, self.cfg, league_code="E0")

        self.assertFalse(report["can_run"])
        self.assertEqual(report["status"], "already_evaluated")
        self.assertIn("already been evaluated", report["blockers"][0])

    def test_active_holdout_claim_blocks_readiness(self) -> None:
        seed_football_seasons(
            self.db,
            league_code="E0",
            seasons=("2021-22", "2022-23", "2023-24", "2024-25"),
        )
        claim_id = claim_holdout_run(
            self.db,
            league_code="E0",
            config_hash=self.cfg.config_hash,
            actor="test",
        )
        try:
            report = check_holdout_readiness(self.db, self.cfg, league_code="E0")
            self.assertFalse(report["can_run"])
            self.assertEqual(report["status"], "in_progress")
        finally:
            release_holdout_run(self.db, claim_id=claim_id)

    def test_too_few_complete_seasons_blocks_holdout(self) -> None:
        seed_football_seasons(
            self.db,
            league_code="E0",
            seasons=("2022-23", "2023-24", "2024-25"),
        )

        report = check_holdout_readiness(self.db, self.cfg, league_code="E0")

        self.assertFalse(report["can_run"])
        self.assertTrue(any("at least" in item for item in report["blockers"]))

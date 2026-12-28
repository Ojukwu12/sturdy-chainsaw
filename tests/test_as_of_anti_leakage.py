"""Acceptance tests: strict as_of anti-leakage filters for matches, odds, and team news."""

from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

from tests.helpers import make_test_env, seed_football_seasons
from predictor.as_of import (
    compute_team_news_adjustment,
    get_finished_matches_as_of,
    get_odds_snapshots_as_of,
    get_team_news_as_of,
)
from predictor.ingestion.base import insert_odds_snapshot
from predictor.ingestion.team_news import add_team_news_event
from predictor.services.forecast_runner import _filter_last_matches


class TestAsOfAntiLeakage(unittest.TestCase):
    def test_last_match_view_excludes_match_on_cutoff_date(self) -> None:
        cutoff = datetime(2026, 1, 10, 18, 0, tzinfo=timezone.utc)
        training = []
        for index, kickoff in enumerate(
            (
                datetime(2026, 1, 8, 18, 0, tzinfo=timezone.utc),
                datetime(2026, 1, 9, 18, 0, tzinfo=timezone.utc),
                cutoff,
                datetime(2026, 1, 11, 18, 0, tzinfo=timezone.utc),
            )
        ):
            training.append(
                {
                    "match_id": f"m{index}",
                    "kickoff_at": kickoff.isoformat(),
                    "home_team_id": "team-a",
                    "away_team_id": "team-b",
                }
            )

        filtered = _filter_last_matches(training, cutoff=cutoff, match_count=5)
        ids = {row["match_id"] for row in filtered}
        self.assertEqual(ids, {"m0", "m1"})

    def test_rejects_matches_not_finished_by_cutoff(self) -> None:
        db, _cfg = make_test_env()
        seed_football_seasons(db, seasons=("2024-25",))
        first = db.fetchone("SELECT * FROM matches ORDER BY kickoff_at ASC LIMIT 1")
        ko = datetime.fromisoformat(first["kickoff_at"].replace("Z", "+00:00"))
        # 30 minutes after kickoff: match is still in progress -> must be rejected
        before_fin = get_finished_matches_as_of(db, league_code="ES1", as_of_cutoff=ko + timedelta(minutes=30))
        self.assertEqual(len(before_fin), 0)
        # 3 hours after kickoff: match is finished -> allowed
        after_fin = get_finished_matches_as_of(db, league_code="ES1", as_of_cutoff=ko + timedelta(hours=3))
        self.assertEqual(len(after_fin), 1)

    def test_odds_filter_rejects_future_and_closing_odds(self) -> None:
        db, _cfg = make_test_env()
        mids = seed_football_seasons(db, seasons=("2024-25",))
        m = db.fetchone("SELECT * FROM matches WHERE match_id = ?", (mids[0],))
        ko = datetime.fromisoformat(m["kickoff_at"].replace("Z", "+00:00"))
        cutoff = ko - timedelta(minutes=60)
        # Snapshot captured AFTER cutoff must be rejected
        insert_odds_snapshot(
            db, match_id=mids[0], source_name="test", bookmaker="pinnacle",
            snapshot_kind="forecast_time", captured_at=cutoff + timedelta(minutes=10),
            market="1x2", selection="home", line_value=None, decimal_odds=2.50,
        )
        # Closing odds already exist in seed -> must NEVER be returned
        found = get_odds_snapshots_as_of(db, match_id=mids[0], as_of_cutoff=cutoff)
        self.assertEqual(found, {})

        # Snapshot captured 200 min before cutoff -> returned as stale_snapshot
        insert_odds_snapshot(
            db, match_id=mids[0], source_name="test", bookmaker="pinnacle",
            snapshot_kind="poll", captured_at=cutoff - timedelta(minutes=200),
            market="1x2", selection="home", line_value=None, decimal_odds=2.20,
        )
        found_stale = get_odds_snapshots_as_of(
            db, match_id=mids[0], as_of_cutoff=cutoff, max_snapshot_age_min=180
        )
        self.assertEqual(found_stale[("1x2", "home", None)]["price_status"], "stale_snapshot")

    def test_team_news_blocks_retroactive_entry_and_handles_retraction(self) -> None:
        db, _cfg = make_test_env()
        mids = seed_football_seasons(db, seasons=("2024-25",))
        m = db.fetchone("SELECT * FROM matches WHERE match_id = ?", (mids[0],))
        ko = datetime.fromisoformat(m["kickoff_at"].replace("Z", "+00:00"))
        cutoff = ko - timedelta(minutes=60)

        # Effective before cutoff, but ENTERED after cutoff -> retroactive leak, must be excluded
        add_team_news_event(
            db, match_id=m["match_id"], team_id=m["home_team_id"],
            event_type="injury",
            effective_at=cutoff - timedelta(minutes=30),
            entered_at=cutoff + timedelta(minutes=15),
            attack_mult=0.85,
        )
        visible_retro = get_team_news_as_of(db, match_id=m["match_id"], as_of_cutoff=cutoff)
        self.assertEqual(len(visible_retro), 0)

        # Legit entry + retraction before cutoff
        ev = add_team_news_event(
            db, match_id=m["match_id"], team_id=m["home_team_id"],
            event_type="injury",
            effective_at=cutoff - timedelta(minutes=40),
            entered_at=cutoff - timedelta(minutes=30),
            attack_mult=0.88,
        )
        visible_active = get_team_news_as_of(db, match_id=m["match_id"], as_of_cutoff=cutoff)
        self.assertEqual(len(visible_active), 1)
        adj = compute_team_news_adjustment(visible_active, team_id=m["home_team_id"], enabled=True)
        self.assertAlmostEqual(adj.attack_mult, 0.88, places=4)

        add_team_news_event(
            db, match_id=m["match_id"], team_id=m["home_team_id"],
            event_type="retraction",
            effective_at=cutoff - timedelta(minutes=20),
            entered_at=cutoff - timedelta(minutes=10),
            supersedes_event_id=int(ev["event_id"]),
            is_retracted=True,
        )
        visible_after_retract = get_team_news_as_of(db, match_id=m["match_id"], as_of_cutoff=cutoff)
        self.assertEqual(len(visible_after_retract), 0)


if __name__ == "__main__":
    unittest.main()

"""Acceptance tests: FastAPI endpoints, token auth, toggles, quota preview, and ingestion parsers."""

from __future__ import annotations

import asyncio
import os
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from psycopg import OperationalError

from tests.helpers import make_test_env
from predictor.ingestion.balldontlie import ingest_games_payload
from predictor.ingestion.base import resolve_or_create_team, upsert_match
from predictor.ingestion.basketball_csv import ingest_basketball_csv_text
from predictor.ingestion.football_data_co_uk import ingest_csv_text
from predictor.ingestion.football_data_org import ingest_matches_payload
from predictor.ingestion.the_odds_api import ingest_odds_events
from predictor.web.app import create_app


class _SyncAsgiClient:
    """Version-independent sync wrapper over httpx.ASGITransport."""

    def __init__(self, app) -> None:
        self._app = app

    def _req(self, method: str, url: str, **kwargs) -> httpx.Response:
        async def _call() -> httpx.Response:
            transport = httpx.ASGITransport(app=self._app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                return await client.request(method, url, **kwargs)

        return asyncio.run(_call())

    def get(self, url: str, **kwargs) -> httpx.Response:
        return self._req("GET", url, **kwargs)

    def post(self, url: str, **kwargs) -> httpx.Response:
        return self._req("POST", url, **kwargs)


class TestApiAndIngestion(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["APP_ACCESS_TOKEN"] = "secret-test-token"
        self.db, self.cfg = make_test_env()
        self.app = create_app(db=self.db, cfg=self.cfg)
        self.client = _SyncAsgiClient(self.app)
        self.headers = {"Authorization": "Bearer secret-test-token"}

    def tearDown(self) -> None:
        self.db.close()

    def test_enabled_league_api_returns_no_disabled_leagues(self) -> None:
        response = self.client.get("/api/leagues?enabled_only=true", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_basketball_csv_narrow_match_window_preserves_consecutive_games(self) -> None:
        csv_text = (
            "date,season,home_team,away_team,home_score,away_score\n"
            "2025-01-01,2024-25,Home Team,Away Team,100,90\n"
            "2025-01-02,2024-25,Home Team,Away Team,101,91\n"
        )
        result = ingest_basketball_csv_text(
            self.db,
            league_code="NBA",
            csv_text=csv_text,
            match_window_hours=12,
        )

        self.assertEqual(result["matches_upserted"], 2)
        matches = self.db.fetchall(
            "SELECT match_id FROM matches WHERE league_code = ? AND season = ?",
            ("NBA", "2024-25"),
        )
        self.assertEqual(len(matches), 2)

    def test_basketball_csv_retries_batch_after_transient_connection_failure(self) -> None:
        csv_text = (
            "date,season,home_team,away_team,home_score,away_score\n"
            "2025-01-01,2024-25,Home Team,Away Team,100,90\n"
            "2025-01-02,2024-25,Home Team,Away Team,101,91\n"
        )
        original_connect = self.db.connect
        connection_attempts = 0

        @contextmanager
        def fail_once():
            nonlocal connection_attempts
            connection_attempts += 1
            if connection_attempts == 2:
                raise OperationalError("simulated temporary disconnect")
            with original_connect() as conn:
                yield conn

        with patch.object(self.db, "connect", side_effect=fail_once):
            result = ingest_basketball_csv_text(
                self.db,
                league_code="NBA",
                csv_text=csv_text,
                match_window_hours=12,
                batch_size=1,
            )

        self.assertEqual(result["matches_upserted"], 2)
        self.assertEqual(connection_attempts, 3)
        matches = self.db.fetchall(
            "SELECT match_id FROM matches WHERE league_code = ? AND season = ?",
            ("NBA", "2024-25"),
        )
        self.assertEqual(len(matches), 2)

    def test_forecast_and_recommendation_model_views_execute_for_every_view(self) -> None:
        for model_view in ("full-season", "last-5", "last-10", "opponent-reaction"):
            with self.subTest(endpoint="forecasts", model_view=model_view):
                response = self.client.get(
                    f"/api/forecasts?league_code=NBA&model_view={model_view}",
                    headers=self.headers,
                )
                self.assertEqual(response.status_code, 200)

            with self.subTest(endpoint="recommendations", model_view=model_view):
                response = self.client.get(
                    f"/api/recommendations?league_code=NBA&model_view={model_view}",
                    headers=self.headers,
                )
                self.assertEqual(response.status_code, 200)

    def test_match_market_grid_and_basketball_layout_are_present(self) -> None:
        response = self.client.get(
            "/api/matches/not-found/market-grid?model_view=opponent-reaction",
            headers=self.headers,
        )
        self.assertEqual(response.status_code, 404)

        html = (Path(__file__).resolve().parents[1] / "src/predictor/web/static/index.html").read_text(
            encoding="utf-8"
        )
        self.assertIn('id="market-board"', html)
        self.assertIn("model probability", html.lower())
        self.assertIn("Games &amp; Markets", html)
        self.assertIn('id="model-recommendation"', html)
        self.assertIn("NBA Player Projections", html)
        self.assertIn("Minutes are projections", html)

    def test_holdout_site_action_requires_current_readiness(self) -> None:
        readiness = self.client.get(
            "/api/holdout/readiness?league_code=E0",
            headers=self.headers,
        )
        self.assertEqual(readiness.status_code, 200)
        self.assertFalse(readiness.json()["can_run"])
        self.assertTrue(readiness.json()["blockers"])

        run = self.client.post(
            "/api/actions/backtest",
            headers=self.headers,
            json={"league_code": "E0", "run_kind": "holdout"},
        )
        self.assertEqual(run.status_code, 409)

    def test_holdout_site_action_rejects_override(self) -> None:
        run = self.client.post(
            "/api/actions/backtest",
            headers=self.headers,
            json={
                "league_code": "E0",
                "run_kind": "holdout",
                "allow_holdout_override": True,
            },
        )
        self.assertEqual(run.status_code, 409)

    def test_player_projection_endpoint_uses_imported_history_and_marks_it_unvalidated(self) -> None:
        kickoff = datetime.now(timezone.utc) + timedelta(days=2)
        home_id = resolve_or_create_team(
            self.db, league_code="NBA", source_name="test", raw_name="Boston Celtics"
        )
        away_id = resolve_or_create_team(
            self.db, league_code="NBA", source_name="test", raw_name="Miami Heat"
        )
        match_id = upsert_match(
            self.db,
            league_code="NBA",
            season="2030-31",
            home_team_id=home_id,
            away_team_id=away_id,
            kickoff_at=kickoff,
            status="scheduled",
            source_name="test",
            external_match_id="player-projection-test",
        )
        for index, points in enumerate((12, 15, 18, 21, 24, 27)):
            played_at = kickoff - timedelta(days=12 - index)
            self.db.execute(
                """
                INSERT INTO player_game_statistics (
                  league_code, person_id, player_name, game_id, player_team_id,
                  opponent_team_id, game_datetime_est, game_type, num_minutes, points
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "NBA",
                    "person-1",
                    "Test Player",
                    f"history-{index}",
                    "team-1",
                    "team-2",
                    played_at.strftime("%Y-%m-%d %H:%M:%S"),
                    "Regular Season",
                    30,
                    points,
                ),
            )

        response = self.client.post(
            f"/api/matches/{match_id}/player-projections",
            headers=self.headers,
            json={
                "person_id": "person-1",
                "markets": ["points", "minutes_played"],
                "lines": {"points": 20.5},
            },
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["status"], "unvalidated")
        self.assertEqual(len(payload["projections"]), 2)
        self.assertEqual(payload["projections"][0]["training_games"], 6)
        self.assertEqual(payload["projections"][0]["line_value"], 20.5)
        self.assertIsNone(payload["projections"][1]["line_value"])

    def test_player_projection_endpoint_returns_not_found_for_missing_match(self) -> None:
        response = self.client.post(
            "/api/matches/not-found/player-projections",
            headers=self.headers,
            json={"person_id": "person-1", "markets": ["points"]},
        )
        self.assertEqual(response.status_code, 404)

    def test_auth_protects_private_endpoints(self) -> None:
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertEqual(self.client.get("/api/overview").status_code, 401)
        ok = self.client.get("/api/overview", headers=self.headers)
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["config_hash"], self.cfg.config_hash)

    def test_toggle_league_writes_audit_log_and_quota_preview(self) -> None:
        res = self.client.post(
            "/api/actions/leagues/ES1/toggle",
            headers=self.headers,
            json={"enabled": True, "reason": "Enable La Liga"},
        )
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()["enabled"])

        audit = self.client.get("/api/audit", headers=self.headers).json()["audit_log"]
        self.assertTrue(any(a["action"] == "toggle_enable" and a["league_code"] == "ES1" for a in audit))

        prev = self.client.get("/api/odds/preview?league_code=NBA", headers=self.headers).json()
        self.assertEqual(prev["sport_key"], "basketball_nba")
        self.assertGreater(prev["estimated_credits"], 0)

    def test_forecast_date_filter_is_applied_in_database_before_limit(self) -> None:
        with patch.object(self.db, "fetchall", wraps=self.db.fetchall) as fetchall:
            response = self.client.get(
                "/api/forecasts?league_code=ES1&kickoff_date=2024-08-15&limit=37",
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200)
        call = fetchall.call_args
        if call is None:
            self.fail("forecast query was not executed")
        query, params = call.args
        self.assertIn("f.kickoff_at >= ?", query)
        self.assertIn("f.kickoff_at < ?", query)
        self.assertLess(query.index("f.kickoff_at < ?"), query.index("LIMIT ?"))
        self.assertEqual(params[1], datetime(2024, 8, 15, tzinfo=timezone.utc))
        self.assertEqual(params[2], datetime(2024, 8, 16, tzinfo=timezone.utc))
        self.assertEqual(params[-1], 37)

    def test_football_csv_rejects_bad_date_with_reason(self) -> None:
        fd_csv = (
            "Date,Time,HomeTeam,AwayTeam,FTHG,FTAG\n"
            "not-a-date,19:00,Mallorca,Real Madrid,1,1\n"
        )
        result = ingest_csv_text(
            self.db,
            league_code="ES1",
            season="2024-25",
            csv_text=fd_csv,
            source_url="https://example.test/SP1.csv",
        )
        self.assertEqual(result["rows_read"], 1)
        self.assertEqual(result["accepted"], 0)
        self.assertEqual(result["skipped"], 1)
        self.assertIn("Unparseable date", result["rejected"][0]["reasons"][0])

    def test_football_csv_stores_derived_matchdays_and_rerun_is_identical(self) -> None:
        fd_csv = (
            "Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,HTHG,HTAG,HC,AC\n"
            "18/08/2024,19:00,Mallorca,Real Madrid,1,1,0,1,4,7\n"
            "18/08/2024,21:00,Sevilla,Barcelona,2,0,1,0,5,6\n"
            "25/08/2024,19:00,Real Madrid,Sevilla,3,1,2,0,8,3\n"
        )
        first = ingest_csv_text(
            self.db,
            league_code="ES1",
            season="2024-25",
            csv_text=fd_csv,
            source_url="https://example.test/SP1.csv",
        )
        second = ingest_csv_text(
            self.db,
            league_code="ES1",
            season="2024-25",
            csv_text=fd_csv,
            source_url="https://example.test/SP1.csv",
        )
        self.assertEqual(first["matches_upserted"], 3)
        self.assertEqual(second["matches_upserted"], 3)
        self.assertEqual(second["odds_inserted"], 0)
        matchdays = [
            r["matchday"]
            for r in self.db.fetchall(
                "SELECT matchday FROM matches WHERE league_code = 'ES1' AND season = '2024-25' "
                "ORDER BY kickoff_at"
            )
        ]
        self.assertEqual(matchdays, [1, 1, 2])
        count = self.db.fetchone(
            "SELECT COUNT(*) AS n FROM matches WHERE league_code = 'ES1' AND season = '2024-25'"
        )
        self.assertEqual(count["n"], 3)

    def test_football_csv_records_checksum_download_and_rejection_summary(self) -> None:
        fd_csv = (
            "Date,Time,HomeTeam,AwayTeam,FTHG,FTAG\n"
            "18/08/2024,19:00,Mallorca,Real Madrid,1,1\n"
            "25/08/2024,19:00,Sevilla,abc,broken,0\n"
        )
        result = ingest_csv_text(
            self.db,
            league_code="ES1",
            season="2024-25",
            csv_text=fd_csv,
            source_url="https://example.test/SP1.csv",
        )
        provenance = result["provenance"]
        self.assertEqual(provenance["source_url"], "https://example.test/SP1.csv")
        self.assertEqual(len(provenance["source_checksum_sha256"]), 64)
        self.assertTrue(provenance["downloaded_at"].endswith("Z"))
        self.assertEqual(result["accepted"], 1)
        self.assertEqual(result["rejected"][0]["reasons"][0], "FTHG must be numeric, got 'broken'")

    def test_football_and_basketball_parsers_are_idempotent(self) -> None:
        fd_csv = (
            "Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,HTHG,HTAG,HC,AC,PSCH,PSCD,PSCA,AvgCH,AvgCD,AvgCA,PC>2.5,PC<2.5,AHCh,PAHH,PAHA\n"
            "18/08/2024,19:00,Mallorca,Real Madrid,1,1,0,1,4,7,6.50,4.20,1.55,6.20,4.10,1.57,1.88,2.02,1.0,1.95,1.95\n"
        )
        r1 = ingest_csv_text(self.db, league_code="ES1", season="2024-25", csv_text=fd_csv)
        r2 = ingest_csv_text(self.db, league_code="ES1", season="2024-25", csv_text=fd_csv)
        self.assertEqual(r1["matches_upserted"], 1)
        self.assertGreater(r1["odds_inserted"], 0)
        self.assertEqual(r2["odds_inserted"], 0)
        imported_stats = self.db.fetchone(
            "SELECT home_half_score, away_half_score, home_corners, away_corners "
            "FROM matches WHERE league_code = 'ES1' ORDER BY kickoff_at LIMIT 1"
        )
        self.assertEqual(
            tuple(imported_stats[k] for k in ("home_half_score", "away_half_score", "home_corners", "away_corners")),
            (0, 1, 4, 7),
        )

        fdo_payload = {
            "matches": [
                {
                    "id": 9991,
                    "matchday": 2,
                    "utcDate": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
                    "status": "SCHEDULED",
                    "season": {"startDate": "2026-08-01"},
                    "homeTeam": {"name": "Real Madrid"},
                    "awayTeam": {"name": "Barcelona"},
                    "score": {"fullTime": {"home": None, "away": None}, "halfTime": {"home": None, "away": None}},
                }
            ]
        }
        self.assertEqual(ingest_matches_payload(self.db, league_code="ES1", payload=fdo_payload)["matches_upserted"], 1)

        odds_events = [
            {
                "id": "odds_ev_1",
                "commence_time": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
                "home_team": "Real Madrid",
                "away_team": "Barcelona",
                "bookmakers": [
                    {
                        "key": "pinnacle",
                        "markets": [
                            {
                                "key": "h2h",
                                "outcomes": [
                                    {"name": "Real Madrid", "price": 1.95},
                                    {"name": "Draw", "price": 3.60},
                                    {"name": "Barcelona", "price": 3.90},
                                ],
                            },
                            {
                                "key": "h2h_q1",
                                "outcomes": [
                                    {"name": "Real Madrid", "price": 1.95},
                                    {"name": "Barcelona", "price": 3.90},
                                ],
                            },
                        ],
                    }
                ],
            }
        ]
        oe = ingest_odds_events(self.db, league_code="ES1", sport_family="football", events=odds_events, snapshot_kind="forecast_time")
        self.assertEqual(oe["odds_inserted"], 5)

        bdl_payload = {
            "data": [
                {
                    "id": 555,
                    "date": "2025-11-10",
                    "season": 2025,
                    "status": "Final",
                    "period": 5,
                    "home_team": {"full_name": "Boston Celtics"},
                    "visitor_team": {"full_name": "Denver Nuggets"},
                    "home_team_score": 122,
                    "visitor_team_score": 119,
                }
            ]
        }
        self.assertEqual(ingest_games_payload(self.db, league_code="NBA", payload=bdl_payload)["matches_upserted"], 1)

        bball_csv = (
            "date,season,home_team,away_team,home_score,away_score,went_to_ot,home_q1,away_q1,home_q2,away_q2,home_q3,away_q3,home_q4,away_q4,ml_home,ml_away,spread_line,spread_home_odds,spread_away_odds,total_line,over_odds,under_odds\n"
            "2025-11-12,2025-26,Boston Celtics,Miami Heat,118,105,0,30,25,29,25,31,28,28,27,1.35,3.40,-7.5,1.91,1.91,220.5,1.90,1.92\n"
        )
        bc = ingest_basketball_csv_text(self.db, league_code="NBA", csv_text=bball_csv)
        self.assertEqual(bc["matches_upserted"], 1)
        self.assertEqual(bc["odds_inserted"], 6)
        quarter_stats = self.db.fetchone(
            "SELECT home_q1_score, away_q4_score, home_score_reg, away_score_reg "
            "FROM matches WHERE league_code = 'NBA' AND home_q1_score IS NOT NULL"
        )
        self.assertEqual(tuple(quarter_stats.values()), (30, 27, 118, 105))


if __name__ == "__main__":
    unittest.main()

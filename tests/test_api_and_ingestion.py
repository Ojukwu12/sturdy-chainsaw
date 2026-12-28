"""Acceptance tests: FastAPI endpoints, token auth, toggles, quota preview, and ingestion parsers."""

from __future__ import annotations

import asyncio
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import httpx

from tests.helpers import make_test_env
from predictor.ingestion.balldontlie import ingest_games_payload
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

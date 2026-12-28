"""Single-command CLI for schema setup, ingestion, toggles, forecasting, scoring, and backtests."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .audit import toggle_league
from .config import load_config
from .db import Database
from .ingestion.basketball_csv import ingest_basketball_csv_text
from .ingestion.player_statistics import ingest_player_statistics_csv
from .scoring.engine import compute_calibration_summary, score_forecasts
from .services.actions import (
    action_fetch_odds,
    action_sync_fixtures,
    action_sync_history,
    preview_odds_fetch,
)
from .services.backtest_runner import run_backtest
from .services.forecast_runner import run_live_forecasts
from .services.holdout_readiness import check_holdout_readiness


def _print(data: Any) -> None:
    print(json.dumps(data, indent=2, sort_keys=True, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="predictor", description="Multi-sport pre-match forecasting CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init-db", help="Apply schema migrations and seed league_registry")

    p_reset = sub.add_parser(
        "reset-db",
        help="Irreversibly clear application data and reseed leagues (manual one-time operation)",
    )
    p_reset.add_argument(
        "--confirm",
        required=True,
        choices=["DELETE-ALL-APP-DATA"],
        help="Required confirmation token; this deletes all application rows in DATABASE_URL",
    )

    p_tog = sub.add_parser("toggle", help="Enable or disable a league forward-only")
    p_tog.add_argument("league_code")
    p_tog.add_argument("--enable", action="store_true")
    p_tog.add_argument("--disable", action="store_true")
    p_tog.add_argument("--actor", default="cli")
    p_tog.add_argument("--reason", default="")

    p_hist = sub.add_parser("sync-history", help="Download football-data.co.uk CSVs (up to 7 seasons)")
    p_hist.add_argument("league_code")
    p_hist.add_argument("--seasons", type=int, default=7)

    p_fix = sub.add_parser("sync-fixtures", help="Sync fixtures/scores for a league")
    p_fix.add_argument("league_code")

    p_prev = sub.add_parser("preview-odds", help="Preview The Odds API credit cost")
    p_prev.add_argument("league_code")

    p_odds = sub.add_parser("fetch-odds", help="Fetch pre-match odds snapshot")
    p_odds.add_argument("league_code")
    p_odds.add_argument("--regions", default=None)
    p_odds.add_argument("--markets", default=None)

    p_csv = sub.add_parser("import-basketball-csv", help="Import historical basketball CSV file")
    p_csv.add_argument("league_code")
    p_csv.add_argument("path")

    p_player_stats = sub.add_parser(
        "import-player-stats",
        help="Validate and import a player-game statistics CSV without using it in forecasts",
    )
    p_player_stats.add_argument("league_code")
    p_player_stats.add_argument("path")

    p_fc = sub.add_parser("forecast", help="Run live pre-match forecasts")
    p_fc.add_argument("league_code")

    p_sc = sub.add_parser("score", help="Score finished forecasts")
    p_sc.add_argument("--league", default=None)
    p_sc.add_argument("--table", default="forecasts", choices=["forecasts", "backtest_forecasts"])

    p_cal = sub.add_parser("calibration", help="Show calibration bands & scoring summary")
    p_cal.add_argument("--league", default=None)
    p_cal.add_argument("--table", default="forecasts", choices=["forecasts", "backtest_forecasts"])

    p_bt = sub.add_parser("backtest", help="Run walk-forward backtest")
    p_bt.add_argument("league_code")
    p_bt.add_argument("--use-team-news", action="store_true")

    p_ho = sub.add_parser("holdout", help="Run one-shot frozen holdout evaluation")
    p_ho.add_argument("league_code")
    p_ho.add_argument("--override", action="store_true", help="Explicitly override one-shot holdout guard")
    p_ho.add_argument("--actor", default="cli")

    p_hr = sub.add_parser(
        "holdout-readiness",
        help="Check completed-season data and dry-run the configured holdout without writing forecasts",
    )
    p_hr.add_argument("league_code")

    args = parser.parse_args(argv)
    cfg = load_config()
    db = Database()

    if args.cmd == "init-db":
        db.init_schema()
        seeded = db.seed_leagues_from_config(cfg)
        _print({"status": "ok", "dialect": db.dialect, "config_hash": cfg.config_hash, "leagues_seeded": seeded})
    elif args.cmd == "reset-db":
        _print(db.reset_app_data(cfg))
    elif args.cmd == "toggle":
        if args.enable == args.disable:
            raise SystemExit("Pass exactly one of --enable or --disable")
        _print(toggle_league(db, league_code=args.league_code, enabled=args.enable, actor=args.actor, reason=args.reason))
    elif args.cmd == "sync-history":
        _print(action_sync_history(db, cfg, league_code=args.league_code, n_seasons=args.seasons, actor="cli"))
    elif args.cmd == "sync-fixtures":
        _print(action_sync_fixtures(db, cfg, league_code=args.league_code, actor="cli"))
    elif args.cmd == "preview-odds":
        _print(preview_odds_fetch(db, cfg, league_code=args.league_code))
    elif args.cmd == "fetch-odds":
        _print(action_fetch_odds(db, cfg, league_code=args.league_code, regions=args.regions, markets=args.markets, actor="cli"))
    elif args.cmd == "import-basketball-csv":
        text = Path(args.path).read_text(encoding="utf-8")
        _print(ingest_basketball_csv_text(db, league_code=args.league_code, csv_text=text))
    elif args.cmd == "import-player-stats":
        with Path(args.path).open("r", encoding="utf-8-sig", newline="") as csv_file:
            _print(
                ingest_player_statistics_csv(
                    db,
                    league_code=args.league_code,
                    csv_file=csv_file,
                )
            )
    elif args.cmd == "forecast":
        _print(run_live_forecasts(db, cfg, league_code=args.league_code))
    elif args.cmd == "score":
        _print(score_forecasts(db, cfg, table=args.table, league_code=args.league))
    elif args.cmd == "calibration":
        _print(compute_calibration_summary(db, cfg, table=args.table, league_code=args.league))
    elif args.cmd == "backtest":
        _print(run_backtest(db, cfg, league_code=args.league_code, run_kind="backtest", use_team_news=args.use_team_news, actor="cli"))
    elif args.cmd == "holdout":
        readiness = check_holdout_readiness(
            db,
            cfg,
            league_code=args.league_code,
            allow_already_evaluated=args.override,
        )
        if not readiness["can_run"]:
            _print(readiness)
            return 2
        _print(
            run_backtest(
                db,
                cfg,
                league_code=args.league_code,
                run_kind="holdout",
                allow_holdout_override=args.override,
                actor=args.actor,
            )
        )
    elif args.cmd == "holdout-readiness":
        _print(check_holdout_readiness(db, cfg, league_code=args.league_code))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

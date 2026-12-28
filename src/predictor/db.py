"""Database abstraction supporting PostgreSQL 15+ (Neon/Vercel) and SQLite test mirror.

Both backends enforce:
- append-only immutability triggers on forecasts, backtest_forecasts, audit_log, team_news_events, player_game_statistics
- NULL-safe uniqueness on odds_snapshots, forecasts, backtest_forecasts
- normalized parameter placeholders (? internally, translated to %s on PostgreSQL)
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, Sequence

from .config import AppConfig, get_database_url
from .ids import ensure_utc, format_iso

SQLITE_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS league_registry (
  league_code         TEXT PRIMARY KEY,
  name                TEXT NOT NULL,
  sport_family        TEXT NOT NULL CHECK (sport_family IN ('football', 'basketball', 'hockey')),
  model_plugin        TEXT NOT NULL,
  refit_mode          TEXT NOT NULL CHECK (refit_mode IN ('matchday', 'rolling_days', 'rolling_games')),
  refit_step          INTEGER CHECK (refit_step IS NULL OR refit_step > 0),
  news_cutoff_min     INTEGER NOT NULL DEFAULT 60 CHECK (news_cutoff_min >= 0),
  max_snapshot_age_min INTEGER NOT NULL DEFAULT 180 CHECK (max_snapshot_age_min > 0),
  enabled             INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
  config_hash         TEXT NOT NULL,
  external_codes_json TEXT NOT NULL DEFAULT '{}',
  created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS teams (
  team_id             TEXT PRIMARY KEY,
  league_code         TEXT NOT NULL REFERENCES league_registry(league_code),
  name                TEXT NOT NULL,
  short_name          TEXT,
  is_active           INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
  created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS team_aliases (
  alias_id            INTEGER PRIMARY KEY AUTOINCREMENT,
  league_code         TEXT NOT NULL REFERENCES league_registry(league_code),
  canonical_team_id   TEXT NOT NULL REFERENCES teams(team_id),
  source_name         TEXT NOT NULL,
  raw_alias           TEXT NOT NULL,
  UNIQUE (league_code, source_name, raw_alias)
);

CREATE TABLE IF NOT EXISTS matches (
  match_id            TEXT PRIMARY KEY,
  league_code         TEXT NOT NULL REFERENCES league_registry(league_code),
  season              TEXT NOT NULL,
  matchday            INTEGER,
  home_team_id        TEXT NOT NULL REFERENCES teams(team_id),
  away_team_id        TEXT NOT NULL REFERENCES teams(team_id),
  kickoff_at          TEXT NOT NULL,
  finished_at         TEXT,
  result_ingested_at  TEXT,
  status              TEXT NOT NULL CHECK (status IN ('scheduled', 'finished', 'postponed', 'cancelled')),
  home_score          INTEGER CHECK (home_score IS NULL OR home_score >= 0),
  away_score          INTEGER CHECK (away_score IS NULL OR away_score >= 0),
  home_score_reg      INTEGER CHECK (home_score_reg IS NULL OR home_score_reg >= 0),
  away_score_reg      INTEGER CHECK (away_score_reg IS NULL OR away_score_reg >= 0),
  went_to_ot          INTEGER NOT NULL DEFAULT 0 CHECK (went_to_ot IN (0, 1)),
  home_half_score     INTEGER CHECK (home_half_score IS NULL OR home_half_score >= 0),
  away_half_score     INTEGER CHECK (away_half_score IS NULL OR away_half_score >= 0),
  home_corners        INTEGER CHECK (home_corners IS NULL OR home_corners >= 0),
  away_corners        INTEGER CHECK (away_corners IS NULL OR away_corners >= 0),
  home_first_half_corners INTEGER CHECK (home_first_half_corners IS NULL OR home_first_half_corners >= 0),
  away_first_half_corners INTEGER CHECK (away_first_half_corners IS NULL OR away_first_half_corners >= 0),
  home_q1_score       INTEGER CHECK (home_q1_score IS NULL OR home_q1_score >= 0),
  away_q1_score       INTEGER CHECK (away_q1_score IS NULL OR away_q1_score >= 0),
  home_q2_score       INTEGER CHECK (home_q2_score IS NULL OR home_q2_score >= 0),
  away_q2_score       INTEGER CHECK (away_q2_score IS NULL OR away_q2_score >= 0),
  home_q3_score       INTEGER CHECK (home_q3_score IS NULL OR home_q3_score >= 0),
  away_q3_score       INTEGER CHECK (away_q3_score IS NULL OR away_q3_score >= 0),
  home_q4_score       INTEGER CHECK (home_q4_score IS NULL OR home_q4_score >= 0),
  away_q4_score       INTEGER CHECK (away_q4_score IS NULL OR away_q4_score >= 0),
  updated_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  CHECK (home_team_id <> away_team_id),
  CHECK (status <> 'finished' OR (home_score IS NOT NULL AND away_score IS NOT NULL))
);

CREATE INDEX IF NOT EXISTS idx_matches_league_kickoff ON matches (league_code, kickoff_at);
CREATE INDEX IF NOT EXISTS idx_matches_league_season_status ON matches (league_code, season, status);

CREATE TABLE IF NOT EXISTS match_source_ids (
  match_id            TEXT NOT NULL REFERENCES matches(match_id),
  source_name         TEXT NOT NULL,
  external_match_id   TEXT NOT NULL,
  PRIMARY KEY (source_name, external_match_id)
);

CREATE TABLE IF NOT EXISTS odds_snapshots (
  snapshot_id         INTEGER PRIMARY KEY AUTOINCREMENT,
  match_id            TEXT NOT NULL REFERENCES matches(match_id),
  source_name         TEXT NOT NULL,
  bookmaker           TEXT NOT NULL,
  snapshot_kind       TEXT NOT NULL CHECK (snapshot_kind IN ('opening', 'forecast_time', 'closing', 'poll')),
  captured_at         TEXT NOT NULL,
  market              TEXT NOT NULL,
  selection           TEXT NOT NULL,
  line_value          REAL,
  decimal_odds        REAL NOT NULL CHECK (decimal_odds > 1.0),
  is_benchmark        INTEGER NOT NULL DEFAULT 0 CHECK (is_benchmark IN (0, 1))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_odds_snapshots_null_safe
ON odds_snapshots (match_id, source_name, bookmaker, snapshot_kind, captured_at, market, selection, COALESCE(line_value, -999999.0));

CREATE INDEX IF NOT EXISTS idx_odds_match_captured ON odds_snapshots (match_id, captured_at);

CREATE TABLE IF NOT EXISTS team_news_events (
  event_id            INTEGER PRIMARY KEY AUTOINCREMENT,
  match_id            TEXT NOT NULL REFERENCES matches(match_id),
  team_id             TEXT NOT NULL REFERENCES teams(team_id),
  event_type          TEXT NOT NULL CHECK (event_type IN ('lineup', 'injury', 'suspension', 'rest', 'travel', 'retraction')),
  effective_at        TEXT NOT NULL,
  entered_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  attack_mult         REAL NOT NULL DEFAULT 1.0 CHECK (attack_mult >= 0.5 AND attack_mult <= 1.5),
  defense_mult        REAL NOT NULL DEFAULT 1.0 CHECK (defense_mult >= 0.5 AND defense_mult <= 1.5),
  pace_mult           REAL NOT NULL DEFAULT 1.0 CHECK (pace_mult >= 0.7 AND pace_mult <= 1.3),
  supersedes_event_id INTEGER REFERENCES team_news_events(event_id),
  is_retracted        INTEGER NOT NULL DEFAULT 0 CHECK (is_retracted IN (0, 1)),
  payload_json        TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_team_news_match_entered ON team_news_events (match_id, entered_at);

CREATE TABLE IF NOT EXISTS model_runs (
  run_id              TEXT PRIMARY KEY,
  run_kind            TEXT NOT NULL CHECK (run_kind IN ('live', 'backtest', 'holdout')),
  league_code         TEXT NOT NULL REFERENCES league_registry(league_code),
  model_plugin        TEXT NOT NULL,
  model_version       TEXT NOT NULL,
  config_hash         TEXT NOT NULL,
  git_sha             TEXT NOT NULL DEFAULT 'unknown',
  seed                INTEGER NOT NULL DEFAULT 0,
  train_start         TEXT,
  train_end           TEXT,
  as_of_cutoff        TEXT NOT NULL,
  use_team_news       INTEGER NOT NULL DEFAULT 0 CHECK (use_team_news IN (0, 1)),
  n_training_matches  INTEGER NOT NULL DEFAULT 0,
  params_json         TEXT NOT NULL DEFAULT '{}',
  created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS forecasts (
  forecast_id         TEXT PRIMARY KEY,
  run_id              TEXT NOT NULL REFERENCES model_runs(run_id),
  generated_at        TEXT NOT NULL,
  kickoff_at          TEXT NOT NULL,
  as_of_cutoff        TEXT NOT NULL,
  news_cutoff_at      TEXT NOT NULL,
  model_version       TEXT NOT NULL,
  config_hash         TEXT NOT NULL,
  league_code         TEXT NOT NULL REFERENCES league_registry(league_code),
  match_id            TEXT NOT NULL REFERENCES matches(match_id),
  market              TEXT NOT NULL,
  selection           TEXT NOT NULL,
  line_value          REAL,
  probability         REAL NOT NULL CHECK (probability >= 0.0 AND probability <= 1.0),
  prob_win            REAL CHECK (prob_win IS NULL OR (prob_win >= 0.0 AND prob_win <= 1.0)),
  prob_half_win       REAL CHECK (prob_half_win IS NULL OR (prob_half_win >= 0.0 AND prob_half_win <= 1.0)),
  prob_push           REAL CHECK (prob_push IS NULL OR (prob_push >= 0.0 AND prob_push <= 1.0)),
  prob_half_loss      REAL CHECK (prob_half_loss IS NULL OR (prob_half_loss >= 0.0 AND prob_half_loss <= 1.0)),
  prob_loss           REAL CHECK (prob_loss IS NULL OR (prob_loss >= 0.0 AND prob_loss <= 1.0)),
  expected_return     REAL,
  joint_method        TEXT NOT NULL CHECK (joint_method IN ('dc_grid', 'mc_sim', 'marginal_fallback')),
  odds_at_forecast    REAL,
  odds_timestamp      TEXT,
  odds_source         TEXT,
  price_status        TEXT NOT NULL CHECK (price_status IN ('captured', 'missing_at_forecast', 'stale_snapshot')),
  drivers_json        TEXT NOT NULL DEFAULT '{}',
  CHECK (as_of_cutoff <= news_cutoff_at),
  CHECK (generated_at < kickoff_at)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_forecasts_null_safe
ON forecasts (run_id, match_id, market, selection, COALESCE(line_value, -999999.0));

CREATE TABLE IF NOT EXISTS backtest_forecasts (
  forecast_id         TEXT PRIMARY KEY,
  run_id              TEXT NOT NULL REFERENCES model_runs(run_id),
  run_kind            TEXT NOT NULL CHECK (run_kind IN ('backtest', 'holdout')),
  generated_at        TEXT NOT NULL,
  kickoff_at          TEXT NOT NULL,
  as_of_cutoff        TEXT NOT NULL,
  news_cutoff_at      TEXT NOT NULL,
  model_version       TEXT NOT NULL,
  config_hash         TEXT NOT NULL,
  league_code         TEXT NOT NULL REFERENCES league_registry(league_code),
  match_id            TEXT NOT NULL REFERENCES matches(match_id),
  market              TEXT NOT NULL,
  selection           TEXT NOT NULL,
  line_value          REAL,
  probability         REAL NOT NULL CHECK (probability >= 0.0 AND probability <= 1.0),
  prob_win            REAL CHECK (prob_win IS NULL OR (prob_win >= 0.0 AND prob_win <= 1.0)),
  prob_half_win       REAL CHECK (prob_half_win IS NULL OR (prob_half_win >= 0.0 AND prob_half_win <= 1.0)),
  prob_push           REAL CHECK (prob_push IS NULL OR (prob_push >= 0.0 AND prob_push <= 1.0)),
  prob_half_loss      REAL CHECK (prob_half_loss IS NULL OR (prob_half_loss >= 0.0 AND prob_half_loss <= 1.0)),
  prob_loss           REAL CHECK (prob_loss IS NULL OR (prob_loss >= 0.0 AND prob_loss <= 1.0)),
  expected_return     REAL,
  joint_method        TEXT NOT NULL CHECK (joint_method IN ('dc_grid', 'mc_sim', 'marginal_fallback')),
  odds_at_forecast    REAL,
  odds_timestamp      TEXT,
  odds_source         TEXT,
  price_status        TEXT NOT NULL CHECK (price_status IN ('captured', 'missing_at_forecast', 'stale_snapshot')),
  drivers_json        TEXT NOT NULL DEFAULT '{}',
  CHECK (as_of_cutoff <= news_cutoff_at)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_bt_forecasts_null_safe
ON backtest_forecasts (run_id, match_id, market, selection, COALESCE(line_value, -999999.0));

CREATE TABLE IF NOT EXISTS forecast_scores (
  forecast_id            TEXT NOT NULL REFERENCES forecasts(forecast_id),
  benchmark_source       TEXT NOT NULL DEFAULT 'pinnacle',
  scoring_version        TEXT NOT NULL DEFAULT 'v2.0',
  closing_bookmaker      TEXT,
  closing_odds           REAL,
  closing_line_value     REAL,
  closing_odds_timestamp TEXT,
  vig_method_primary     TEXT NOT NULL,
  vig_margin             REAL,
  fair_prob_primary      REAL,
  fair_prob_power        REAL,
  fair_prob_shin         REAL,
  fair_prob_proportional REAL,
  settlement_status      TEXT NOT NULL CHECK (settlement_status IN ('win', 'half_win', 'push', 'half_loss', 'loss', 'void')),
  outcome_realized       REAL CHECK (outcome_realized IS NULL OR (outcome_realized >= 0.0 AND outcome_realized <= 1.0)),
  brier_component        REAL,
  log_loss_component     REAL,
  rps_component          REAL,
  clv_odds_ratio         REAL,
  clv_fair_edge          REAL,
  scored_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  PRIMARY KEY (forecast_id, benchmark_source, scoring_version)
);

CREATE TABLE IF NOT EXISTS backtest_forecast_scores (
  forecast_id            TEXT NOT NULL REFERENCES backtest_forecasts(forecast_id),
  benchmark_source       TEXT NOT NULL DEFAULT 'pinnacle',
  scoring_version        TEXT NOT NULL DEFAULT 'v2.0',
  closing_bookmaker      TEXT,
  closing_odds           REAL,
  closing_line_value     REAL,
  closing_odds_timestamp TEXT,
  vig_method_primary     TEXT NOT NULL,
  vig_margin             REAL,
  fair_prob_primary      REAL,
  fair_prob_power        REAL,
  fair_prob_shin         REAL,
  fair_prob_proportional REAL,
  settlement_status      TEXT NOT NULL CHECK (settlement_status IN ('win', 'half_win', 'push', 'half_loss', 'loss', 'void')),
  outcome_realized       REAL CHECK (outcome_realized IS NULL OR (outcome_realized >= 0.0 AND outcome_realized <= 1.0)),
  brier_component        REAL,
  log_loss_component     REAL,
  rps_component          REAL,
  clv_odds_ratio         REAL,
  clv_fair_edge          REAL,
  scored_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  PRIMARY KEY (forecast_id, benchmark_source, scoring_version)
);

CREATE TABLE IF NOT EXISTS audit_log (
  audit_id            INTEGER PRIMARY KEY AUTOINCREMENT,
  changed_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  actor               TEXT NOT NULL,
  action              TEXT NOT NULL CHECK (
    action IN (
      'config_change', 'toggle_enable', 'toggle_disable', 'model_release',
      'holdout_eval', 'manual_action', 'team_news_entry', 'ingestion_run'
    )
  ),
  league_code         TEXT REFERENCES league_registry(league_code),
  old_hash            TEXT,
  new_hash            TEXT,
  details_json        TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS holdout_run_locks (
  league_code         TEXT NOT NULL REFERENCES league_registry(league_code),
  config_hash         TEXT NOT NULL,
  claim_id            TEXT NOT NULL UNIQUE,
  started_at          TEXT NOT NULL,
  actor               TEXT NOT NULL,
  PRIMARY KEY (league_code, config_hash)
);

CREATE TABLE IF NOT EXISTS ingestion_runs (
  ingestion_id        TEXT PRIMARY KEY,
  source_name         TEXT NOT NULL,
  sport_family        TEXT,
  league_code         TEXT REFERENCES league_registry(league_code),
  started_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
  finished_at         TEXT,
  status              TEXT NOT NULL CHECK (status IN ('running', 'ok', 'partial', 'failed')),
  rows_upserted       INTEGER NOT NULL DEFAULT 0,
  credits_used        INTEGER,
  credits_remaining   INTEGER,
  message             TEXT,
  details_json        TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS api_quota_log (
  quota_id            INTEGER PRIMARY KEY AUTOINCREMENT,
  provider            TEXT NOT NULL,
  league_code         TEXT REFERENCES league_registry(league_code),
  endpoint            TEXT NOT NULL,
  estimated_credits   INTEGER NOT NULL DEFAULT 0,
  credits_used        INTEGER,
  credits_remaining   INTEGER,
  recorded_at         TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS player_game_statistics (
  league_code          TEXT NOT NULL REFERENCES league_registry(league_code),
  person_id            TEXT NOT NULL,
  player_name          TEXT,
  game_id              TEXT NOT NULL,
  player_team_id       TEXT NOT NULL,
  opponent_team_id     TEXT NOT NULL,
  game_datetime_est    TEXT NOT NULL,
  game_type            TEXT NOT NULL,
  num_minutes          REAL,
  points               INTEGER,
  assists              INTEGER,
  blocks               INTEGER,
  steals               INTEGER,
  field_goals_attempted INTEGER,
  field_goals_made     INTEGER,
  field_goals_pct      REAL,
  threes_attempted     INTEGER,
  threes_made          INTEGER,
  threes_pct           REAL,
  free_throws_attempted INTEGER,
  free_throws_made     INTEGER,
  free_throws_pct      REAL,
  rebounds_defensive   INTEGER,
  rebounds_offensive   INTEGER,
  rebounds_total       INTEGER,
  fouls_personal       INTEGER,
  turnovers            INTEGER,
  plus_minus_points    INTEGER,
  PRIMARY KEY (league_code, person_id, game_id)
);

CREATE INDEX IF NOT EXISTS idx_player_stats_game ON player_game_statistics (league_code, game_id);
CREATE INDEX IF NOT EXISTS idx_player_stats_team_date ON player_game_statistics (league_code, player_team_id, game_datetime_est);

CREATE TRIGGER IF NOT EXISTS trg_player_stats_no_update
BEFORE UPDATE ON player_game_statistics
BEGIN
  SELECT RAISE(ABORT, 'Table player_game_statistics is append-only; updates and deletes are forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_player_stats_no_delete
BEFORE DELETE ON player_game_statistics
BEGIN
  SELECT RAISE(ABORT, 'Table player_game_statistics is append-only; updates and deletes are forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_forecasts_no_update
BEFORE UPDATE ON forecasts
BEGIN
  SELECT RAISE(ABORT, 'Table forecasts is append-only; updates and deletes are forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_forecasts_no_delete
BEFORE DELETE ON forecasts
BEGIN
  SELECT RAISE(ABORT, 'Table forecasts is append-only; updates and deletes are forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_bt_forecasts_no_update
BEFORE UPDATE ON backtest_forecasts
BEGIN
  SELECT RAISE(ABORT, 'Table backtest_forecasts is append-only; updates and deletes are forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_bt_forecasts_no_delete
BEFORE DELETE ON backtest_forecasts
BEGIN
  SELECT RAISE(ABORT, 'Table backtest_forecasts is append-only; updates and deletes are forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_update
BEFORE UPDATE ON audit_log
BEGIN
  SELECT RAISE(ABORT, 'Table audit_log is append-only; updates and deletes are forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_audit_no_delete
BEFORE DELETE ON audit_log
BEGIN
  SELECT RAISE(ABORT, 'Table audit_log is append-only; updates and deletes are forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_team_news_no_update
BEFORE UPDATE ON team_news_events
BEGIN
  SELECT RAISE(ABORT, 'Table team_news_events is append-only; updates and deletes are forbidden');
END;

CREATE TRIGGER IF NOT EXISTS trg_team_news_no_delete
BEFORE DELETE ON team_news_events
BEGIN
  SELECT RAISE(ABORT, 'Table team_news_events is append-only; updates and deletes are forbidden');
END;
"""

APP_DATA_DELETE_ORDER = (
    "forecast_scores",
    "backtest_forecast_scores",
    "forecasts",
    "backtest_forecasts",
    "team_news_events",
    "player_game_statistics",
    "odds_snapshots",
    "match_source_ids",
    "holdout_run_locks",
    "audit_log",
    "ingestion_runs",
    "api_quota_log",
    "model_runs",
    "matches",
    "team_aliases",
    "teams",
    "league_registry",
)

SQLITE_APPEND_ONLY_TABLES = (
    ("forecasts", "trg_forecasts_no_update", "trg_forecasts_no_delete"),
    ("backtest_forecasts", "trg_bt_forecasts_no_update", "trg_bt_forecasts_no_delete"),
    ("audit_log", "trg_audit_no_update", "trg_audit_no_delete"),
    ("team_news_events", "trg_team_news_no_update", "trg_team_news_no_delete"),
    ("player_game_statistics", "trg_player_stats_no_update", "trg_player_stats_no_delete"),
)

POSTGRES_APPEND_ONLY_TABLES = (
    ("forecasts", "trg_forecasts_no_update", "trg_forecasts_no_truncate"),
    ("backtest_forecasts", "trg_backtest_forecasts_no_update", "trg_backtest_forecasts_no_truncate"),
    ("audit_log", "trg_audit_no_update", "trg_audit_no_truncate"),
    ("team_news_events", "trg_team_news_no_update", "trg_team_news_no_truncate"),
    ("player_game_statistics", "trg_player_game_statistics_no_update", "trg_player_game_statistics_no_truncate"),
)


class Database:
    """Thin, explicit SQL wrapper for PostgreSQL (psycopg3) and SQLite."""

    def __init__(self, url: str | None = None) -> None:
        self.url = get_database_url() if url is None else url.strip()
        if not self.url:
            raise ValueError("Database URL must not be empty")
        self.is_postgres = self.url.startswith("postgres://") or self.url.startswith("postgresql://")
        self.is_sqlite = self.url.startswith("sqlite:")
        if not (self.is_postgres or self.is_sqlite):
            raise ValueError(f"Unsupported DATABASE_URL scheme: {self.url}")
        self._memory_conn: sqlite3.Connection | None = None
        if self.is_sqlite and self.url in ("sqlite:///:memory:", "sqlite://"):
            self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
            self._memory_conn.row_factory = sqlite3.Row
            self._memory_conn.execute("PRAGMA foreign_keys = ON;")

    @property
    def dialect(self) -> str:
        return "postgres" if self.is_postgres else "sqlite"

    def _sqlite_path(self) -> str:
        if self.url.startswith("sqlite:///"):
            return self.url[len("sqlite:///"):]
        return self.url[len("sqlite://"):]

    def _translate_sql(self, sql: str) -> str:
        if self.is_postgres:
            return sql.replace("?", "%s")
        return sql

    def _normalize_param(self, val: Any) -> Any:
        if isinstance(val, datetime):
            return ensure_utc(val) if self.is_postgres else format_iso(val)
        if isinstance(val, bool) and self.is_sqlite:
            return 1 if val else 0
        if isinstance(val, (dict, list)):
            return json.dumps(val, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return val

    @contextmanager
    def connect(self) -> Iterator[Any]:
        if self.is_sqlite:
            if self._memory_conn is not None:
                try:
                    yield self._memory_conn
                    self._memory_conn.commit()
                except Exception:
                    self._memory_conn.rollback()
                    raise
                return
            conn = sqlite3.connect(self._sqlite_path(), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        else:
            import psycopg
            from psycopg.rows import dict_row

            url = self.url
            if url.startswith("postgres://"):
                url = "postgresql://" + url[len("postgres://"):]
            conn = psycopg.connect(url, row_factory=dict_row)
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def execute(self, sql: str, params: Sequence[Any] = (), conn: Any | None = None) -> Any:
        q = self._translate_sql(sql)
        norm = tuple(self._normalize_param(p) for p in params)
        if conn is not None:
            return conn.execute(q, norm)
        with self.connect() as c:
            return c.execute(q, norm)

    def executemany(
        self,
        sql: str,
        params: Sequence[Sequence[Any]],
        conn: Any | None = None,
    ) -> Any:
        q = self._translate_sql(sql)
        normalized = [tuple(self._normalize_param(value) for value in row) for row in params]
        if conn is not None:
            return conn.executemany(q, normalized)
        with self.connect() as c:
            return c.executemany(q, normalized)

    def fetchall(self, sql: str, params: Sequence[Any] = (), conn: Any | None = None) -> list[dict[str, Any]]:
        q = self._translate_sql(sql)
        norm = tuple(self._normalize_param(p) for p in params)
        if conn is not None:
            rows = conn.execute(q, norm).fetchall()
        else:
            with self.connect() as c:
                rows = c.execute(q, norm).fetchall()
        return [self._row_to_dict(r) for r in rows]

    def fetchone(self, sql: str, params: Sequence[Any] = (), conn: Any | None = None) -> dict[str, Any] | None:
        rows = self.fetchall(sql, params, conn=conn)
        return rows[0] if rows else None

    @staticmethod
    def _row_to_dict(row: Any) -> dict[str, Any]:
        if isinstance(row, dict):
            return dict(row)
        return {k: row[k] for k in row.keys()}

    def init_schema(self, migrations_dir: Path | None = None) -> None:
        """Apply schema migrations idempotently."""
        if self.is_sqlite:
            with self.connect() as conn:
                conn.executescript(SQLITE_SCHEMA)
                existing_columns = {
                    row["name"] for row in conn.execute("PRAGMA table_info(matches)").fetchall()
                }
                period_columns = (
                    "home_half_score",
                    "away_half_score",
                    "home_corners",
                    "away_corners",
                    "home_first_half_corners",
                    "away_first_half_corners",
                    "home_q1_score",
                    "away_q1_score",
                    "home_q2_score",
                    "away_q2_score",
                    "home_q3_score",
                    "away_q3_score",
                    "home_q4_score",
                    "away_q4_score",
                )
                for column in period_columns:
                    if column not in existing_columns:
                        conn.execute(f"ALTER TABLE matches ADD COLUMN {column} INTEGER")
                player_columns = {
                    row["name"] for row in conn.execute("PRAGMA table_info(player_game_statistics)").fetchall()
                }
                if "player_name" not in player_columns:
                    conn.execute("ALTER TABLE player_game_statistics ADD COLUMN player_name TEXT")
            return

        if migrations_dir is None:
            migrations_dir = Path(__file__).resolve().parents[2] / "migrations"
        sql_files = sorted(migrations_dir.glob("*.sql"))
        with self.connect() as conn:
            for sql_file in sql_files:
                conn.execute(sql_file.read_text(encoding="utf-8"))

    def seed_leagues_from_config(self, cfg: AppConfig) -> int:
        """Idempotently seed league_registry rows from config.yaml."""
        with self.connect() as conn:
            return self._seed_leagues_from_config(cfg, conn)

    def reset_app_data(self, cfg: AppConfig) -> dict[str, Any]:
        """Clear application rows, reseed leagues, and restore append-only triggers atomically."""
        self.init_schema()
        deleted: dict[str, int] = {}
        with self.connect() as conn:
            if self.is_sqlite:
                conn.execute("BEGIN IMMEDIATE")
            self._drop_append_only_triggers(conn)
            for table in APP_DATA_DELETE_ORDER:
                cursor = self.execute(f"DELETE FROM {table}", conn=conn)
                deleted[table] = max(0, int(cursor.rowcount))
            seeded = self._seed_leagues_from_config(cfg, conn)
            self._create_append_only_triggers(conn)
        return {
            "status": "reset",
            "dialect": self.dialect,
            "rows_deleted": deleted,
            "leagues_seeded": seeded,
        }

    def _seed_leagues_from_config(self, cfg: AppConfig, conn: Any) -> int:
        count = 0
        for lg in cfg.raw.get("leagues", []):
            sport_cfg = cfg.sport(lg["sport_family"])
            ext_json = json.dumps(lg.get("external_codes", {}), sort_keys=True)
            existing = self.fetchone(
                "SELECT league_code FROM league_registry WHERE league_code = ?",
                (lg["league_code"],),
                conn=conn,
            )
            if existing is None:
                self.execute(
                    """
                    INSERT INTO league_registry (
                      league_code, name, sport_family, model_plugin, refit_mode,
                      refit_step, news_cutoff_min, max_snapshot_age_min, enabled,
                      config_hash, external_codes_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        lg["league_code"],
                        lg["name"],
                        lg["sport_family"],
                        lg["model_plugin"],
                        lg["refit_mode"],
                        lg.get("refit_step"),
                        int(lg.get("news_cutoff_min", sport_cfg["news_cutoff_min"])),
                        int(cfg.governance["max_snapshot_age_min"]),
                        bool(lg.get("enabled", False)),
                        cfg.config_hash,
                        ext_json,
                    ),
                    conn=conn,
                )
                count += 1
        return count

    def _drop_append_only_triggers(self, conn: Any) -> None:
        if self.is_sqlite:
            for trigger_spec in SQLITE_APPEND_ONLY_TABLES:
                self.execute(f"DROP TRIGGER IF EXISTS {trigger_spec[1]}", conn=conn)
                self.execute(f"DROP TRIGGER IF EXISTS {trigger_spec[2]}", conn=conn)
            return

        for table, update_delete_trigger, truncate_trigger in POSTGRES_APPEND_ONLY_TABLES:
            self.execute(f"DROP TRIGGER IF EXISTS {update_delete_trigger} ON {table}", conn=conn)
            self.execute(f"DROP TRIGGER IF EXISTS {truncate_trigger} ON {table}", conn=conn)

    def _create_append_only_triggers(self, conn: Any) -> None:
        if self.is_sqlite:
            for table, update_trigger, delete_trigger in SQLITE_APPEND_ONLY_TABLES:
                self.execute(
                    f"""
                    CREATE TRIGGER {update_trigger} BEFORE UPDATE ON {table}
                    BEGIN
                      SELECT RAISE(ABORT, 'Table {table} is append-only; updates and deletes are forbidden');
                    END
                    """,
                    conn=conn,
                )
                self.execute(
                    f"""
                    CREATE TRIGGER {delete_trigger} BEFORE DELETE ON {table}
                    BEGIN
                      SELECT RAISE(ABORT, 'Table {table} is append-only; updates and deletes are forbidden');
                    END
                    """,
                    conn=conn,
                )
            return

        for table, update_delete_trigger, truncate_trigger in POSTGRES_APPEND_ONLY_TABLES:
            self.execute(
                f"""
                CREATE TRIGGER {update_delete_trigger}
                BEFORE UPDATE OR DELETE ON {table}
                FOR EACH ROW EXECUTE FUNCTION prevent_mutation()
                """,
                conn=conn,
            )
            self.execute(
                f"""
                CREATE TRIGGER {truncate_trigger}
                BEFORE TRUNCATE ON {table}
                FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation()
                """,
                conn=conn,
            )

    def close(self) -> None:
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None

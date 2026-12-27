-- Multi-Sport Pre-Match Forecasting System: Schema v2.0 (PostgreSQL 15+)
-- Enforces append-only immutability (UPDATE/DELETE/TRUNCATE) on forecasts,
-- backtest_forecasts, audit_log, and team_news_events.

CREATE TABLE IF NOT EXISTS league_registry (
  league_code       TEXT PRIMARY KEY,
  name              TEXT NOT NULL,
  sport_family      TEXT NOT NULL CHECK (sport_family IN ('football', 'basketball', 'hockey')),
  model_plugin      TEXT NOT NULL,
  refit_mode        TEXT NOT NULL CHECK (refit_mode IN ('matchday', 'rolling_days', 'rolling_games')),
  refit_step        INT CHECK (refit_step IS NULL OR refit_step > 0),
  news_cutoff_min   INT NOT NULL DEFAULT 60 CHECK (news_cutoff_min >= 0),
  max_snapshot_age_min INT NOT NULL DEFAULT 180 CHECK (max_snapshot_age_min > 0),
  enabled           BOOLEAN NOT NULL DEFAULT FALSE,
  config_hash       TEXT NOT NULL,
  external_codes_json JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS teams (
  team_id           TEXT PRIMARY KEY,
  league_code       TEXT NOT NULL REFERENCES league_registry(league_code),
  name              TEXT NOT NULL,
  short_name        TEXT,
  is_active         BOOLEAN NOT NULL DEFAULT TRUE,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS team_aliases (
  alias_id          BIGSERIAL PRIMARY KEY,
  league_code       TEXT NOT NULL REFERENCES league_registry(league_code),
  canonical_team_id TEXT NOT NULL REFERENCES teams(team_id),
  source_name       TEXT NOT NULL,
  raw_alias         TEXT NOT NULL,
  UNIQUE (league_code, source_name, raw_alias)
);

CREATE TABLE IF NOT EXISTS matches (
  match_id          TEXT PRIMARY KEY,
  league_code       TEXT NOT NULL REFERENCES league_registry(league_code),
  season            TEXT NOT NULL,
  matchday          INT,
  home_team_id      TEXT NOT NULL REFERENCES teams(team_id),
  away_team_id      TEXT NOT NULL REFERENCES teams(team_id),
  kickoff_at        TIMESTAMPTZ NOT NULL,
  finished_at       TIMESTAMPTZ,
  result_ingested_at TIMESTAMPTZ,
  status            TEXT NOT NULL CHECK (status IN ('scheduled', 'finished', 'postponed', 'cancelled')),
  home_score        INT CHECK (home_score IS NULL OR home_score >= 0),
  away_score        INT CHECK (away_score IS NULL OR away_score >= 0),
  home_score_reg    INT CHECK (home_score_reg IS NULL OR home_score_reg >= 0),
  away_score_reg    INT CHECK (away_score_reg IS NULL OR away_score_reg >= 0),
  went_to_ot        BOOLEAN NOT NULL DEFAULT FALSE,
  updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  CONSTRAINT chk_distinct_teams CHECK (home_team_id <> away_team_id),
  CONSTRAINT chk_finished_has_score CHECK (
    status <> 'finished' OR (home_score IS NOT NULL AND away_score IS NOT NULL)
  )
);

CREATE INDEX IF NOT EXISTS idx_matches_league_kickoff ON matches (league_code, kickoff_at);
CREATE INDEX IF NOT EXISTS idx_matches_league_season_status ON matches (league_code, season, status);

CREATE TABLE IF NOT EXISTS match_source_ids (
  match_id          TEXT NOT NULL REFERENCES matches(match_id),
  source_name       TEXT NOT NULL,
  external_match_id TEXT NOT NULL,
  PRIMARY KEY (source_name, external_match_id)
);

CREATE TABLE IF NOT EXISTS odds_snapshots (
  snapshot_id       BIGSERIAL PRIMARY KEY,
  match_id          TEXT NOT NULL REFERENCES matches(match_id),
  source_name       TEXT NOT NULL,
  bookmaker         TEXT NOT NULL,
  snapshot_kind     TEXT NOT NULL CHECK (snapshot_kind IN ('opening', 'forecast_time', 'closing', 'poll')),
  captured_at       TIMESTAMPTZ NOT NULL,
  market            TEXT NOT NULL,
  selection         TEXT NOT NULL,
  line_value        NUMERIC(6,2),
  decimal_odds      NUMERIC(8,4) NOT NULL CHECK (decimal_odds > 1.0),
  is_benchmark      BOOLEAN NOT NULL DEFAULT FALSE,
  UNIQUE NULLS NOT DISTINCT (match_id, source_name, bookmaker, snapshot_kind, captured_at, market, selection, line_value)
);

CREATE INDEX IF NOT EXISTS idx_odds_match_captured ON odds_snapshots (match_id, captured_at);
CREATE INDEX IF NOT EXISTS idx_odds_kind_market ON odds_snapshots (snapshot_kind, market);

CREATE TABLE IF NOT EXISTS team_news_events (
  event_id          BIGSERIAL PRIMARY KEY,
  match_id          TEXT NOT NULL REFERENCES matches(match_id),
  team_id           TEXT NOT NULL REFERENCES teams(team_id),
  event_type        TEXT NOT NULL CHECK (event_type IN ('lineup', 'injury', 'suspension', 'rest', 'travel', 'retraction')),
  effective_at      TIMESTAMPTZ NOT NULL,
  entered_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  attack_mult       DOUBLE PRECISION NOT NULL DEFAULT 1.0 CHECK (attack_mult >= 0.5 AND attack_mult <= 1.5),
  defense_mult      DOUBLE PRECISION NOT NULL DEFAULT 1.0 CHECK (defense_mult >= 0.5 AND defense_mult <= 1.5),
  pace_mult         DOUBLE PRECISION NOT NULL DEFAULT 1.0 CHECK (pace_mult >= 0.7 AND pace_mult <= 1.3),
  supersedes_event_id BIGINT REFERENCES team_news_events(event_id),
  is_retracted      BOOLEAN NOT NULL DEFAULT FALSE,
  payload_json      JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE INDEX IF NOT EXISTS idx_team_news_match_entered ON team_news_events (match_id, entered_at);

CREATE TABLE IF NOT EXISTS model_runs (
  run_id            UUID PRIMARY KEY,
  run_kind          TEXT NOT NULL CHECK (run_kind IN ('live', 'backtest', 'holdout')),
  league_code       TEXT NOT NULL REFERENCES league_registry(league_code),
  model_plugin      TEXT NOT NULL,
  model_version     TEXT NOT NULL,
  config_hash       TEXT NOT NULL,
  git_sha           TEXT NOT NULL DEFAULT 'unknown',
  seed              BIGINT NOT NULL DEFAULT 0,
  train_start       TIMESTAMPTZ,
  train_end         TIMESTAMPTZ,
  as_of_cutoff      TIMESTAMPTZ NOT NULL,
  use_team_news     BOOLEAN NOT NULL DEFAULT FALSE,
  n_training_matches INT NOT NULL DEFAULT 0,
  params_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
  created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_model_runs_league_kind ON model_runs (league_code, run_kind, created_at);

-- LIVE FORECASTS ONLY (append-only)
CREATE TABLE IF NOT EXISTS forecasts (
  forecast_id       UUID PRIMARY KEY,
  run_id            UUID NOT NULL REFERENCES model_runs(run_id),
  generated_at      TIMESTAMPTZ NOT NULL,
  kickoff_at        TIMESTAMPTZ NOT NULL,
  as_of_cutoff      TIMESTAMPTZ NOT NULL,
  news_cutoff_at    TIMESTAMPTZ NOT NULL,
  model_version     TEXT NOT NULL,
  config_hash       TEXT NOT NULL,
  league_code       TEXT NOT NULL REFERENCES league_registry(league_code),
  match_id          TEXT NOT NULL REFERENCES matches(match_id),
  market            TEXT NOT NULL,
  selection         TEXT NOT NULL,
  line_value        NUMERIC(6,2),
  probability       DOUBLE PRECISION NOT NULL CHECK (probability >= 0.0 AND probability <= 1.0),
  prob_win          DOUBLE PRECISION CHECK (prob_win IS NULL OR (prob_win >= 0.0 AND prob_win <= 1.0)),
  prob_half_win     DOUBLE PRECISION CHECK (prob_half_win IS NULL OR (prob_half_win >= 0.0 AND prob_half_win <= 1.0)),
  prob_push         DOUBLE PRECISION CHECK (prob_push IS NULL OR (prob_push >= 0.0 AND prob_push <= 1.0)),
  prob_half_loss    DOUBLE PRECISION CHECK (prob_half_loss IS NULL OR (prob_half_loss >= 0.0 AND prob_half_loss <= 1.0)),
  prob_loss         DOUBLE PRECISION CHECK (prob_loss IS NULL OR (prob_loss >= 0.0 AND prob_loss <= 1.0)),
  expected_return   DOUBLE PRECISION,
  joint_method      TEXT NOT NULL CHECK (joint_method IN ('dc_grid', 'mc_sim', 'marginal_fallback')),
  odds_at_forecast  NUMERIC(8,4),
  odds_timestamp    TIMESTAMPTZ,
  odds_source       TEXT,
  price_status      TEXT NOT NULL CHECK (price_status IN ('captured', 'missing_at_forecast', 'stale_snapshot')),
  drivers_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
  CONSTRAINT chk_live_as_of_before_cutoff CHECK (as_of_cutoff <= news_cutoff_at),
  CONSTRAINT chk_live_generated_before_kickoff CHECK (generated_at < kickoff_at),
  UNIQUE NULLS NOT DISTINCT (run_id, match_id, market, selection, line_value)
);

CREATE INDEX IF NOT EXISTS idx_forecasts_league_match ON forecasts (league_code, match_id);
CREATE INDEX IF NOT EXISTS idx_forecasts_config_hash ON forecasts (config_hash);

-- BACKTEST & HOLDOUT FORECASTS (separate table, append-only)
CREATE TABLE IF NOT EXISTS backtest_forecasts (
  forecast_id       UUID PRIMARY KEY,
  run_id            UUID NOT NULL REFERENCES model_runs(run_id),
  run_kind          TEXT NOT NULL CHECK (run_kind IN ('backtest', 'holdout')),
  generated_at      TIMESTAMPTZ NOT NULL,
  kickoff_at        TIMESTAMPTZ NOT NULL,
  as_of_cutoff      TIMESTAMPTZ NOT NULL,
  news_cutoff_at    TIMESTAMPTZ NOT NULL,
  model_version     TEXT NOT NULL,
  config_hash       TEXT NOT NULL,
  league_code       TEXT NOT NULL REFERENCES league_registry(league_code),
  match_id          TEXT NOT NULL REFERENCES matches(match_id),
  market            TEXT NOT NULL,
  selection         TEXT NOT NULL,
  line_value        NUMERIC(6,2),
  probability       DOUBLE PRECISION NOT NULL CHECK (probability >= 0.0 AND probability <= 1.0),
  prob_win          DOUBLE PRECISION CHECK (prob_win IS NULL OR (prob_win >= 0.0 AND prob_win <= 1.0)),
  prob_half_win     DOUBLE PRECISION CHECK (prob_half_win IS NULL OR (prob_half_win >= 0.0 AND prob_half_win <= 1.0)),
  prob_push         DOUBLE PRECISION CHECK (prob_push IS NULL OR (prob_push >= 0.0 AND prob_push <= 1.0)),
  prob_half_loss    DOUBLE PRECISION CHECK (prob_half_loss IS NULL OR (prob_half_loss >= 0.0 AND prob_half_loss <= 1.0)),
  prob_loss         DOUBLE PRECISION CHECK (prob_loss IS NULL OR (prob_loss >= 0.0 AND prob_loss <= 1.0)),
  expected_return   DOUBLE PRECISION,
  joint_method      TEXT NOT NULL CHECK (joint_method IN ('dc_grid', 'mc_sim', 'marginal_fallback')),
  odds_at_forecast  NUMERIC(8,4),
  odds_timestamp    TIMESTAMPTZ,
  odds_source       TEXT,
  price_status      TEXT NOT NULL CHECK (price_status IN ('captured', 'missing_at_forecast', 'stale_snapshot')),
  drivers_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
  CONSTRAINT chk_bt_as_of_before_cutoff CHECK (as_of_cutoff <= news_cutoff_at),
  UNIQUE NULLS NOT DISTINCT (run_id, match_id, market, selection, line_value)
);

CREATE INDEX IF NOT EXISTS idx_bt_forecasts_run ON backtest_forecasts (run_id, match_id);
CREATE INDEX IF NOT EXISTS idx_bt_forecasts_league_kind ON backtest_forecasts (league_code, run_kind);

-- SCORING TABLES (separate from append-only forecasts)
CREATE TABLE IF NOT EXISTS forecast_scores (
  forecast_id            UUID NOT NULL REFERENCES forecasts(forecast_id),
  benchmark_source       TEXT NOT NULL DEFAULT 'pinnacle',
  scoring_version        TEXT NOT NULL DEFAULT 'v2.0',
  closing_bookmaker      TEXT,
  closing_odds           NUMERIC(8,4),
  closing_line_value     NUMERIC(6,2),
  closing_odds_timestamp TIMESTAMPTZ,
  vig_method_primary     TEXT NOT NULL,
  vig_margin             DOUBLE PRECISION,
  fair_prob_primary      DOUBLE PRECISION,
  fair_prob_power        DOUBLE PRECISION,
  fair_prob_shin         DOUBLE PRECISION,
  fair_prob_proportional DOUBLE PRECISION,
  settlement_status      TEXT NOT NULL CHECK (settlement_status IN ('win', 'half_win', 'push', 'half_loss', 'loss', 'void')),
  outcome_realized       DOUBLE PRECISION CHECK (outcome_realized IS NULL OR (outcome_realized >= 0.0 AND outcome_realized <= 1.0)),
  brier_component        DOUBLE PRECISION,
  log_loss_component     DOUBLE PRECISION,
  rps_component          DOUBLE PRECISION,
  clv_odds_ratio         DOUBLE PRECISION,
  clv_fair_edge          DOUBLE PRECISION,
  scored_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (forecast_id, benchmark_source, scoring_version)
);

CREATE TABLE IF NOT EXISTS backtest_forecast_scores (
  forecast_id            UUID NOT NULL REFERENCES backtest_forecasts(forecast_id),
  benchmark_source       TEXT NOT NULL DEFAULT 'pinnacle',
  scoring_version        TEXT NOT NULL DEFAULT 'v2.0',
  closing_bookmaker      TEXT,
  closing_odds           NUMERIC(8,4),
  closing_line_value     NUMERIC(6,2),
  closing_odds_timestamp TIMESTAMPTZ,
  vig_method_primary     TEXT NOT NULL,
  vig_margin             DOUBLE PRECISION,
  fair_prob_primary      DOUBLE PRECISION,
  fair_prob_power        DOUBLE PRECISION,
  fair_prob_shin         DOUBLE PRECISION,
  fair_prob_proportional DOUBLE PRECISION,
  settlement_status      TEXT NOT NULL CHECK (settlement_status IN ('win', 'half_win', 'push', 'half_loss', 'loss', 'void')),
  outcome_realized       DOUBLE PRECISION CHECK (outcome_realized IS NULL OR (outcome_realized >= 0.0 AND outcome_realized <= 1.0)),
  brier_component        DOUBLE PRECISION,
  log_loss_component     DOUBLE PRECISION,
  rps_component          DOUBLE PRECISION,
  clv_odds_ratio         DOUBLE PRECISION,
  clv_fair_edge          DOUBLE PRECISION,
  scored_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  PRIMARY KEY (forecast_id, benchmark_source, scoring_version)
);

CREATE TABLE IF NOT EXISTS audit_log (
  audit_id          BIGSERIAL PRIMARY KEY,
  changed_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  actor             TEXT NOT NULL,
  action            TEXT NOT NULL CHECK (
    action IN (
      'config_change',
      'toggle_enable',
      'toggle_disable',
      'model_release',
      'holdout_eval',
      'manual_action',
      'team_news_entry',
      'ingestion_run'
    )
  ),
  league_code       TEXT REFERENCES league_registry(league_code),
  old_hash          TEXT,
  new_hash          TEXT,
  details_json      JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS ingestion_runs (
  ingestion_id      UUID PRIMARY KEY,
  source_name       TEXT NOT NULL,
  sport_family      TEXT,
  league_code       TEXT REFERENCES league_registry(league_code),
  started_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
  finished_at       TIMESTAMPTZ,
  status            TEXT NOT NULL CHECK (status IN ('running', 'ok', 'partial', 'failed')),
  rows_upserted     INT NOT NULL DEFAULT 0,
  credits_used      INT,
  credits_remaining INT,
  message           TEXT,
  details_json      JSONB NOT NULL DEFAULT '{}'::jsonb
);

CREATE TABLE IF NOT EXISTS api_quota_log (
  quota_id          BIGSERIAL PRIMARY KEY,
  provider          TEXT NOT NULL,
  league_code       TEXT REFERENCES league_registry(league_code),
  endpoint          TEXT NOT NULL,
  estimated_credits INT NOT NULL DEFAULT 0,
  credits_used      INT,
  credits_remaining INT,
  recorded_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- APPEND-ONLY IMMUTABILITY TRIGGERS (block UPDATE, DELETE, and TRUNCATE)
CREATE OR REPLACE FUNCTION prevent_mutation() RETURNS TRIGGER AS $$
BEGIN
  RAISE EXCEPTION 'Table % is append-only; updates, deletes, and truncates are forbidden', TG_TABLE_NAME;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_forecasts_no_update ON forecasts;
CREATE TRIGGER trg_forecasts_no_update
BEFORE UPDATE OR DELETE ON forecasts
FOR EACH ROW EXECUTE FUNCTION prevent_mutation();

DROP TRIGGER IF EXISTS trg_forecasts_no_truncate ON forecasts;
CREATE TRIGGER trg_forecasts_no_truncate
BEFORE TRUNCATE ON forecasts
FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation();

DROP TRIGGER IF EXISTS trg_backtest_forecasts_no_update ON backtest_forecasts;
CREATE TRIGGER trg_backtest_forecasts_no_update
BEFORE UPDATE OR DELETE ON backtest_forecasts
FOR EACH ROW EXECUTE FUNCTION prevent_mutation();

DROP TRIGGER IF EXISTS trg_backtest_forecasts_no_truncate ON backtest_forecasts;
CREATE TRIGGER trg_backtest_forecasts_no_truncate
BEFORE TRUNCATE ON backtest_forecasts
FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation();

DROP TRIGGER IF EXISTS trg_audit_no_update ON audit_log;
CREATE TRIGGER trg_audit_no_update
BEFORE UPDATE OR DELETE ON audit_log
FOR EACH ROW EXECUTE FUNCTION prevent_mutation();

DROP TRIGGER IF EXISTS trg_audit_no_truncate ON audit_log;
CREATE TRIGGER trg_audit_no_truncate
BEFORE TRUNCATE ON audit_log
FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation();

DROP TRIGGER IF EXISTS trg_team_news_no_update ON team_news_events;
CREATE TRIGGER trg_team_news_no_update
BEFORE UPDATE OR DELETE ON team_news_events
FOR EACH ROW EXECUTE FUNCTION prevent_mutation();

DROP TRIGGER IF EXISTS trg_team_news_no_truncate ON team_news_events;
CREATE TRIGGER trg_team_news_no_truncate
BEFORE TRUNCATE ON team_news_events
FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation();

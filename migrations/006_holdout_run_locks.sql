CREATE TABLE IF NOT EXISTS holdout_run_locks (
  league_code TEXT NOT NULL REFERENCES league_registry(league_code),
  config_hash TEXT NOT NULL,
  claim_id TEXT NOT NULL UNIQUE,
  started_at TEXT NOT NULL,
  actor TEXT NOT NULL,
  PRIMARY KEY (league_code, config_hash)
);

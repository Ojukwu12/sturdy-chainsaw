CREATE TABLE IF NOT EXISTS player_game_statistics (
  league_code           TEXT NOT NULL REFERENCES league_registry(league_code),
  person_id             TEXT NOT NULL,
  game_id               TEXT NOT NULL,
  player_team_id        TEXT NOT NULL,
  opponent_team_id      TEXT NOT NULL,
  game_datetime_est     TEXT NOT NULL,
  game_type             TEXT NOT NULL,
  num_minutes           DOUBLE PRECISION,
  points                INT,
  assists               INT,
  blocks                INT,
  steals                INT,
  field_goals_attempted INT,
  field_goals_made      INT,
  field_goals_pct       DOUBLE PRECISION,
  threes_attempted      INT,
  threes_made           INT,
  threes_pct            DOUBLE PRECISION,
  free_throws_attempted INT,
  free_throws_made      INT,
  free_throws_pct       DOUBLE PRECISION,
  rebounds_defensive    INT,
  rebounds_offensive    INT,
  rebounds_total        INT,
  fouls_personal        INT,
  turnovers             INT,
  plus_minus_points     INT,
  PRIMARY KEY (league_code, person_id, game_id)
);

CREATE INDEX IF NOT EXISTS idx_player_stats_game
  ON player_game_statistics (league_code, game_id);
CREATE INDEX IF NOT EXISTS idx_player_stats_team_date
  ON player_game_statistics (league_code, player_team_id, game_datetime_est);

DROP TRIGGER IF EXISTS trg_player_game_statistics_no_update ON player_game_statistics;
CREATE TRIGGER trg_player_game_statistics_no_update
BEFORE UPDATE OR DELETE ON player_game_statistics
FOR EACH ROW EXECUTE FUNCTION prevent_mutation();

DROP TRIGGER IF EXISTS trg_player_game_statistics_no_truncate ON player_game_statistics;
CREATE TRIGGER trg_player_game_statistics_no_truncate
BEFORE TRUNCATE ON player_game_statistics
FOR EACH STATEMENT EXECUTE FUNCTION prevent_mutation();

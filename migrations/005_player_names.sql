ALTER TABLE player_game_statistics
  ADD COLUMN IF NOT EXISTS player_name TEXT;

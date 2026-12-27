-- Pre-seeded league registry rows (all disabled initially; toggle forward-only via UI/CLI)
-- Hockey sport_family is reserved in schema CHECK constraint for future plugins (e.g. KHL).

INSERT INTO league_registry (
  league_code, name, sport_family, model_plugin, refit_mode, refit_step,
  news_cutoff_min, max_snapshot_age_min, enabled, config_hash, external_codes_json
) VALUES
  ('ES1', 'La Liga', 'football', 'football_dixon_coles', 'matchday', 1, 60, 180, FALSE, 'SEED',
   '{"football_data_co_uk":"SP1","football_data_org":"PD","the_odds_api":"soccer_spain_la_liga"}'::jsonb),
  ('E0', 'Premier League', 'football', 'football_dixon_coles', 'matchday', 1, 60, 180, FALSE, 'SEED',
   '{"football_data_co_uk":"E0","football_data_org":"PL","the_odds_api":"soccer_epl"}'::jsonb),
  ('D1', 'Bundesliga', 'football', 'football_dixon_coles', 'matchday', 1, 60, 180, FALSE, 'SEED',
   '{"football_data_co_uk":"D1","football_data_org":"BL1","the_odds_api":"soccer_germany_bundesliga"}'::jsonb),
  ('I1', 'Serie A', 'football', 'football_dixon_coles', 'matchday', 1, 60, 180, FALSE, 'SEED',
   '{"football_data_co_uk":"I1","football_data_org":"SA","the_odds_api":"soccer_italy_serie_a"}'::jsonb),
  ('F1', 'Ligue 1', 'football', 'football_dixon_coles', 'matchday', 1, 60, 180, FALSE, 'SEED',
   '{"football_data_co_uk":"F1","football_data_org":"FL1","the_odds_api":"soccer_france_ligue_one"}'::jsonb),
  ('NBA', 'NBA', 'basketball', 'basketball_rating_sim', 'rolling_days', 7, 45, 180, FALSE, 'SEED',
   '{"balldontlie":"NBA","the_odds_api":"basketball_nba"}'::jsonb),
  ('CBA', 'Chinese Basketball Association', 'basketball', 'basketball_rating_sim', 'rolling_days', 7, 45, 180, FALSE, 'SEED',
   '{"the_odds_api":"basketball_china_cba"}'::jsonb)
ON CONFLICT (league_code) DO NOTHING;

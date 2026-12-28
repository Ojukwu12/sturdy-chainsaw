# Multi-Sport Pre-Match Forecasting Platform (v2.0)

Private, pre-match statistical forecasting engine with a **shared governance core** (append-only ledgers, anti-leakage `as_of` filters, audit logging, vig removal, scoring, calibration bands) and **sport-specific statistical plugins**:

* **Football (`football_dixon_coles`):** Time-decayed Dixon–Coles MLE with analytical gradients, L2 shrinkage for promoted/low-sample teams, $\tau$ non-negativity guard, and a single normalized scoreline grid (`M=12`). Derives `1x2`, `double_chance`, `btts`, `totals`, `team_total_home/away`, `asian_handicap` (`.0`, `.25`, `.5`, `.75`), `correct_score`, and `clean_sheet_home/away`.
* **Basketball (`basketball_rating_sim`):** Time-decayed ridge off/def rating + pace + home-court model with deterministic seeded Monte Carlo simulation including overtime loops. Derives `moneyline`, `spread`, `totals`, and `team_total_home/away`.
  Quarter winner and totals forecasts are enabled only after at least 40 imported matches contain all four quarter scores.
* **NBA player projections:** A research-only, recency-weighted empirical baseline supports points, rebounds, assists, steals, blocks, and minutes from imported player logs. It requires at least five prior active games from the last ten, filters strictly before the fixture cutoff, and is explicitly labeled unvalidated; it is not used by the team forecast or holdout pipeline.
* **Football period/stat markets:** First-/second-half goal totals and full-match corners totals are enabled only after at least 30 training matches contain the corresponding data. First-half corners require a separate source; the default feeds do not provide them.
* **Hockey:** Reserved in `league_registry.sport_family` for a future dedicated plugin (e.g., `KHL`).

Pre-seeded leagues (disabled initially, toggled forward-only via UI/CLI):
`ES1` (La Liga), `E0` (Premier League), `D1` (Bundesliga), `I1` (Serie A), `F1` (Ligue 1), `NBA`, `CBA`.

---

## Hosting Architecture (Vercel + Neon Postgres)

* **App & API:** FastAPI served via Vercel Python Functions (`api/index.py` + `vercel.json`) with a zero-dependency web console (`src/predictor/web/static/`). Runtime dependencies in `requirements.txt` stay well under Vercel’s 250 MB serverless limit (no heavy `scipy`/`pandas` wheels required at runtime).
* **Database:** **Neon Serverless Postgres** (PostgreSQL 16/17 via Vercel Marketplace integration — Vercel retired standalone Vercel Postgres in favor of Neon). Enforces `UNIQUE NULLS NOT DISTINCT` and `UPDATE`/`DELETE`/`TRUNCATE` immutability triggers on `forecasts`, `backtest_forecasts`, `audit_log`, and `team_news_events`.
* **Heavy / Scheduled Jobs:** GitHub Actions workflows (`.github/workflows/`) run scheduled polls and multi-season walk-forward backtests directly against Neon with no serverless timeout.

---

## Quick Deploy to Vercel

1. **Create a Neon Postgres database** (inside Vercel → *Storage / Marketplace → Neon*). Copy the pooled `DATABASE_URL`.
2. **Initialize/apply schema migrations & pre-seeded leagues** (run locally pointing at Neon after each schema update):
   ```bash
   pip install -e ".[postgres]"
   DATABASE_URL="postgresql://..." predictor init-db
   ```
3. **Set Environment Variables in Vercel** (see `.env.example`):
   * `DATABASE_URL`
   * `APP_ACCESS_TOKEN` *(required — strong random secret for UI/API login)*
   * `THE_ODDS_API_KEY` *(free tier: 500 credits/month)*
   * `FOOTBALL_DATA_ORG_TOKEN` *(free tier)*
   * `BALLDONTLIE_API_KEY` *(free tier — recommended cloud-safe NBA adapter)*
4. **Push to GitHub & Import on Vercel** — deploys automatically using `vercel.json` and `api/index.py`.
5. **Open the URL, enter `APP_ACCESS_TOKEN`**, enable `ES1` (or `NBA`) forward-only under **One-Click Controls**, preview credit cost, sync data, and run your first live forecast.

NBA fixture sync is intentionally limited to a recent/upcoming window for the free API rate limit. Import historical NBA CSV seasons for walk-forward backtests; include `home_q1,away_q1,...,home_q4,away_q4` to train quarter markets. Re-sync football history after applying migration 003 to ingest halftime goals and full-match corners from available CSV columns.

GitHub Actions requires the `DATABASE_URL` repository secret and fails before installing or running jobs if it is missing. Local runs still default to SQLite when `DATABASE_URL` is unset.

In the Recommended view, standard market picks are ranked by predicted probability; qualifying Hail Mary picks are screened for positive expected edge and ranked by Kelly fraction derived from their stored outcome distribution. Calibration reports include the market log-loss benchmark; edge-claim eligibility also requires at least the configured minimum number of scored forecasts and CLV-bearing matches, plus a match-clustered 95% normal confidence interval for mean CLV ratio whose lower bound exceeds 1.

The Model Recommendations view groups candidates by fixture and ranks them by positive expected return and market-implied probability gap, not raw probability alone. A formal model recommendation also requires the configured calibration sample; a smaller sample is labeled provisional. Each game page shows its three configured risk slots plus the separate value-first recommendation for Full Season, Last 5, Last 10, and Opponent Reaction views.

---

## CLI Reference

```bash
predictor init-db
predictor reset-db --confirm DELETE-ALL-APP-DATA  # Irreversible; run manually once with app/jobs stopped
predictor toggle ES1 --enable --reason "Start La Liga"
predictor sync-history ES1 --seasons 7
predictor sync-fixtures ES1
predictor preview-odds ES1
predictor fetch-odds ES1
predictor import-basketball-csv NBA ./nba_history.csv
predictor import-player-stats NBA ./PlayerStatistics.csv
predictor forecast ES1
predictor score --league NBA --table forecasts
predictor calibration --league NBA --table forecasts
predictor score --league NBA --table backtest_forecasts
predictor calibration --league NBA --table backtest_forecasts
predictor backtest ES1
predictor holdout-readiness E0    # Read-only checks plus non-persistent forecast dry-run
predictor holdout ES1              # One-shot guard enforced via audit_log
```

The E0 holdout-readiness check requires enough complete seasons for warmup,
walk-forward, and holdout, verifies that the candidate season has no scheduled
or postponed fixtures, and requires at least 80% of the median completed-match
count from the previous three complete seasons. It dry-runs the forecasts
without inserting forecast or audit rows. Missing historical forecast-time odds
are reported as a warning: probability accuracy can still be evaluated, but
value/CLV conclusions remain unassessed.

The site exposes this check under **One-Click Controls**. Its E0 holdout button
stays disabled until the live readiness check passes and the API repeats that
check at execution time; the site cannot override the one-shot guard. A weekly
GitHub Actions job runs the read-only check against the configured database and
stores the JSON report as a 90-day artifact. This worker does not fetch external
data or run the holdout. It applies idempotent schema migrations first so a
new holdout-lock table is available before checking readiness.

`import-player-stats` validates the Kaggle player-game CSV schema and streams rows
into an append-only staging table. It preserves the source's `gameDateTimeEst`
text as-is and stores a player name when the CSV includes `playerName` or
`firstName`/`lastName`. Naive timestamps are interpreted as America/New_York by
the experimental player projection endpoint. The endpoint accepts a player ID
and optional market lines:

```http
POST /api/matches/{match_id}/player-projections
Authorization: Bearer <APP_ACCESS_TOKEN>
Content-Type: application/json

{"person_id":"2544","markets":["points","rebounds"],"lines":{"points":22.5}}
```

These projections are not persisted, recommended, or included in holdout scoring.
The current endpoint requires a caller-supplied player ID and line; it does not
yet integrate OddsPapi or determine player availability. Minutes are reported as
a projection, not as a confirmed sportsbook market.

Live forecast probabilities are immutable. Use **Score finished live forecasts**
to append settlements and proper-scoring results; investigate errors across
calibration samples and adjust only future forecasts. Do not edit or replace an
incorrect historical prediction.

`reset-db` clears all application rows from the configured `DATABASE_URL`, keeps
the schema/triggers, and reseeds leagues from `config.yaml`. It is never run by
application startup; run it only when the app and scheduled jobs are stopped.
For win-rate calibration, score completed live forecasts with `predictor score
--league NBA --table forecasts`, then select **Live Scored** in the calibration
view. The same view's **Backtest Scored** source reports the backtest bands.
Bands show full-win rate as well as mean settlement outcome; half wins/losses
affect the latter, while pushes and voids are excluded from scored outcomes.

## Running Automated Tests

```bash
pip install -e ".[dev]"
pytest
```

All tests run against an in-memory SQLite mirror with identical append-only triggers and NULL-safe unique indexes (no Docker required locally). To initialize PostgreSQL directly, apply the migrations in order: `migrations/001_initial_schema.sql`, `migrations/002_seed_registry.sql`, `migrations/003_period_and_corners_stats.sql`, `migrations/004_player_game_statistics.sql`, `migrations/005_player_names.sql`, then `migrations/006_holdout_run_locks.sql`.

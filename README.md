# Multi-Sport Pre-Match Forecasting Platform (v2.0)

Private, pre-match statistical forecasting engine with a **shared governance core** (append-only ledgers, anti-leakage `as_of` filters, audit logging, vig removal, scoring, calibration bands) and **sport-specific statistical plugins**:

* **Football (`football_dixon_coles`):** Time-decayed Dixon–Coles MLE with analytical gradients, L2 shrinkage for promoted/low-sample teams, $\tau$ non-negativity guard, and a single normalized scoreline grid (`M=12`). Derives `1x2`, `double_chance`, `btts`, `totals`, `team_total_home/away`, `asian_handicap` (`.0`, `.25`, `.5`, `.75`), `correct_score`, and `clean_sheet_home/away`.
* **Basketball (`basketball_rating_sim`):** Time-decayed ridge off/def rating + pace + home-court model with deterministic seeded Monte Carlo simulation including overtime loops. Derives `moneyline`, `spread`, `totals`, and `team_total_home/away`.
  Quarter winner and totals forecasts are enabled only after at least 40 imported matches contain all four quarter scores.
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

---

## CLI Reference

```bash
predictor init-db
predictor toggle ES1 --enable --reason "Start La Liga"
predictor sync-history ES1 --seasons 7
predictor sync-fixtures ES1
predictor preview-odds ES1
predictor fetch-odds ES1
predictor import-basketball-csv NBA ./nba_history.csv
predictor forecast ES1
predictor score --league ES1
predictor calibration --league ES1 --table forecasts
predictor backtest ES1
predictor holdout ES1              # One-shot guard enforced via audit_log
```

## Running Automated Tests

```bash
pip install -e ".[dev]"
pytest
```

All tests run against an in-memory SQLite mirror with identical append-only triggers and NULL-safe unique indexes (no Docker required locally). To initialize PostgreSQL directly, apply the migrations in order: `migrations/001_initial_schema.sql`, `migrations/002_seed_registry.sql`, then `migrations/003_period_and_corners_stats.sql`.

# Handoff: Phase 7 Inventory and Holdout Guide

## Purpose

This document records work completed through Gate 6, the Phase 7 readiness inventory, and how to run a holdout when explicitly approved. Phase 7 was read-only: no deployment or holdout evaluation was performed.

## Work Completed

### Gate 0: Baseline

- Full baseline suite passed: 39 tests.
- Verified `DATABASE_URL` handling and CI workflow validation.
- Environment variables were listed.
- Repository structure was inventoried.

### Gate 1: Data Source Research

- Research covered football-data.co.uk, football-data.org, odds history, the Kaggle NBA dataset, Reep, and possible xG sources.
- Confirmed the La Liga CSV column mismatch for matchday: matchday is not in football-data.co.uk CSVs and must be derived.
- Recommended football-data.org as the primary fixture source and football-data.co.uk as the fallback.
- Found that the Odds API historical odds endpoint is paid-only.
- Found that Reep does not cover NBA and that exact La Liga coverage needs further verification.

### Gate 2: Agreed Code Issues

- Added empty, whitespace, unset, and valid Postgres database URL coverage.
- Changed recommendation ranking to model probability.
- Added margin-removed market probability to edge calculations.
- Marked longshot/Hail Mary recommendations as `unvalidated`.
- Confirmed half-open calibration bands with inclusive final band.
- Confirmed CLV eligibility rules and missing-CLV rejection.
- Confirmed Brier and log-loss market benchmarks.
- Added stored-forecast update immutability coverage.

### Gate 3: La Liga Data Loader

- Added row validation and rejection reasons.
- Added matchday derivation and storage.
- Added source URL, download timestamp, and SHA-256 checksum provenance.
- Added duplicate rerun and bad-date tests.

### Gate 4: Model Views

- Preserved the existing full-season Dixon-Coles fit.
- Added separate `last-5` and `last-10` model-view runs.
- Added a separate opponent-reaction run tagged as `insufficient_data`.
- Added cutoff and sample-size storage.
- Added cutoff-date leakage coverage.

### Gate 5: Pick Slots

- Added config keys under `recommendations.pick_slots`.
- Added low-risk, high-risk/high-probability, and high-risk/low-probability slot selection.
- Added positive-gap and at-most-one-slot rules.
- Added `no pick` behavior and a match-picks API endpoint.

### Gate 6: UI

- Updated the UI palette to the requested colors.
- Added enabled-league filtering.
- Added league -> matchday -> fixture -> match navigation.
- Added match-view tabs and pick slots.
- Added the market-grid API and table columns.
- Added a 375px layout and a 1280px layout.
- Added WCAG contrast checks.
- Added responsive screenshots:
  - `phase6-375.png`
  - `phase6-1280.png`
- Full suite after Gate 6: 55 tests passed.

## Phase 7 Scope

The initial Phase 7 inventory was read-only. The user later explicitly approved a
research-only NBA player-market prototype and basketball-specific UI. That
continuation does not enable new betting markets or make the prototype eligible
for recommendations or holdout scoring.

### Corners Model

- Full-match corner columns exist: `home_corners`, `away_corners`.
- Migration 003 defines full-match corner storage.
- The football loader reads `HC` and `AC`.
- Full-match corner settlement and marginal prediction code exist.
- Missing: enough verified historical rows for 30 matches and a first-half corner source.
- Status: partial data; current model is TOO EARLY for first-half corners.

### Half-Time Model

- Half-time goals are stored in `home_half_score` and `away_half_score`.
- Migration 003 defines those columns.
- The football loader reads `HTHG` and `HTAG`.
- Settlement and marginal first-/second-half total predictions exist.
- Missing: 30 eligible matches with complete half-time data for governed activation.
- Status: partial data; activation remains gated.

### Player Markets

- NBA `player_game_statistics` storage and an append-only importer exist.
- Required identifiers include `personId`, `gameId`, `teamId`, opponent team, EST game datetime, and game type.
- Migration 004 provides append-only storage.
- A research-only rolling empirical projection prototype now supports points,
  rebounds, assists, steals, blocks, and minutes from prior imported player logs.
- The endpoint filters strictly before the fixture cutoff and requires five
  eligible games from a ten-game lookback.
- Kaggle IDs and optional lines are caller-supplied. An authoritative snapshot,
  checksums, join rates, point-in-time availability, OddsPapi payload, safe
  player-name mapping, and a football player market source remain unverified.
- Status: implemented prototype; unvalidated and not available to recommendations
  or holdout scoring.

### Basketball Pick Layout

- Quarter-market prediction and settlement code exists.
- Quarter markets are gated by at least 40 NBA matches with all four quarter scores.
- Match detail now includes a basketball-only research panel with manual player
  ID, market, and optional line inputs. It is not a sportsbook line feed or a
  recommendation surface.
- Status: prototype implemented; live data flow not verified.

## Required Evidence

- Schema: `migrations/003_period_and_corners_stats.sql`
- Schema: `migrations/004_player_game_statistics.sql`
- Football period/corners config: `config.yaml`
- Football period/corners model: `src/predictor/models/football_dixon_coles.py`
- Basketball quarter model: `src/predictor/models/basketball_rating_sim.py`
- Player importer: `src/predictor/ingestion/player_statistics.py`

## Current Test Summary

- Full suite after Gate 6: 55 passed, 0 failed.
- After the NBA prototype UI changes: full suite **62 passed**; focused
  player/API/schema tests **35 passed**.
- After holdout-readiness and fixture-market changes, focused tests passed:
  **43 passed**. The latest full suite passed: **72 passed**.
- Pylance reported no diagnostics in the new player model or service. Remaining
  `app.py` diagnostics were unused-symbol warnings.
- Node.js was unavailable for `node --check`. With the static assets served
  locally, the basketball panel rendered at 375px and 1280px with no document
  horizontal overflow. No authenticated local service or live data flow was
  tested.
- No holdout evaluation was run.

## Phase 7 Conclusion

| Area | Status | Evidence / blocker |
| --- | --- | --- |
| Full-match corners | Partial; not ready for activation | Loader/model paths exist, but verified sample counts are unavailable. |
| Half-time goals | Partial; not ready for activation | Loader/model paths exist, but 30 complete eligible matches have not been verified. |
| First-half corners | Too early | No verified first-half corner source or sample. |
| Player markets | Research-only prototype; unvalidated | A rolling empirical NBA projection endpoint supports six markets from prior imported logs. There is no authoritative snapshot/checksum, provider payload, verified name mapping, join-rate report, or player-availability source. No football player source is established. |
| Basketball pick layout | Prototype implemented | An NBA-only manual projection panel is present on match detail; it does not retrieve sportsbook lines or provide picks. |

## Follow-on: Holdout Readiness and Fixture-First Markets

After the inventory, the user approved implementing a recurring readiness check
and reorganizing football forecasts around fixtures and markets. The holdout
remains unrun.

- Added a database-only E0 readiness report and `predictor holdout-readiness E0`.
  It requires enough complete seasons for warmup/walk-forward/holdout, rejects
  seasons with open fixtures or incomplete scores, and checks the candidate
  season against 80% of the prior three complete seasons' median match count.
- Readiness runs a non-persistent forecast preflight. Missing historical odds
  warn that value/CLV cannot be assessed, but do not block probability scoring.
- Added a weekly GitHub Actions readiness report artifact. It does not ingest
  data or execute the holdout.
- Added an atomic database holdout lock. CLI and API execution re-check
  readiness; the E0 site action remains disabled unless ready and cannot use an
  override.
- Reworked the Games & Markets UI into league/matchday/fixture navigation with
  fixture-specific market boards, model views, risk slots, and value-first
  recommendations. Historical live forecasts remain immutable; scoring appends
  settlement results.
- The populated intended database is still not available here, so E0 readiness
  and actual historical data quality have not been verified against production.

No local SQLite database file was present in the workspace during this inventory, and no production database was queried. Therefore, all data readiness counts remain unverified; the configured sample thresholds are not evidence that those thresholds have been met. The prototype does not change this readiness status. Do not enable new markets or tune against the holdout based on this report.

The user selected private, non-commercial research and approved Kaggle NBA
box-score data for a private prototype; its NBA.com provenance leaves upstream
rights unresolved, so do not redistribute it. OddsPapi was selected for
evaluation, but no API key or real payload has been supplied or validated. The
previously authorized one-shot holdout has **not** run and remains blocked until
the intended populated database and league are confirmed and the modeling
configuration is frozen. Do not substitute synthetic data.

## Holdout Runbook (Do Not Run Without Explicit Approval)

The configured holdout is the most recent completed season (`holdout_seasons: 1`), and the runner evaluates it separately from the walk-forward backtest. It logs a `holdout_eval` audit event keyed by league and configuration hash; a second run is blocked unless an explicit override is supplied.

Before dispatching:

1. Confirm the repository's GitHub Actions `DATABASE_URL` secret points to the intended Postgres database, with migrations and the target league's finished historical seasons loaded.
2. Confirm the league code and that the latest completed season is the intended holdout. The workflow accepts `ES1`, `E0`, `D1`, `I1`, `F1`, `NBA`, and `CBA`.
3. Freeze configuration and modeling choices before the run. Do not inspect holdout outcomes during development, tune based on them, or repeatedly rerun to select a better result.
4. Use the holdout only for its final evaluation/report. Do not select an override to bypass the one-shot guard without deliberate authorization.

To run through GitHub:

1. Open **Actions** → **Walk-Forward Backtest / Holdout** → **Run workflow**.
2. Select the target `league_code`; set `mode` to `holdout`.
3. Leave `override_holdout` unchecked for the first run. Dispatch and retain the resulting run/report for the final evaluation.

Alternatively, from the project environment with the intended `DATABASE_URL` set, run `predictor holdout ES1` (replace `ES1` with the selected league). The CLI uses the same one-shot guard. Do not run either method as part of Phase 7; no holdout has been executed here.

## Worktree Caveats

- `.env.example` was modified before implementation and remains outside the implementation summary.
- `phase6-375.png` and `phase6-1280.png` are responsive screenshot artifacts.
- No deployment was performed.

## Open Questions

- Is the paid The Odds API historical endpoint approved for storing forecast-time odds snapshots?
- Which exact Kaggle snapshot should be authoritative, including its file snapshot date and SHA-256 checksums?
- Should Reep be adopted for football entity resolution once exact La Liga and team coverage is verified?
- Is the football-data.co.uk fixture-order matchday derivation acceptable for each season?
- Was no master document containing an exact Part B market-grid specification found in the workspace?

## Next Recommended Step

Do not activate new markets or run the holdout yet. Pin the approved Kaggle NBA
snapshot with its source date and checksums; configure OddsPapi credentials
outside chat and validate real payloads, player joins, and availability without
guessing identities. Verify the period/corner data counts from the intended
database. Only after data readiness is established and the configuration is
frozen should the explicitly authorized one-shot holdout be considered.

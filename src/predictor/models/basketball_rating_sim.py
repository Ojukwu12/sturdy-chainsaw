"""Basketball team off/def rating + pace + home-court Monte Carlo plugin (incl. OT).

Pure deterministic Python using seeded random.Random so Vercel serverless bundles
stay tiny and backtests remain byte-for-byte reproducible.
"""

from __future__ import annotations

import math
import random
from datetime import datetime
from typing import Any

from ..as_of import TeamNewsAdjustment
from ..ids import ensure_utc
from .base import FittedModel, MarketPrediction


def _solve_linear_system(a: list[list[float]], b: list[float]) -> list[float]:
    """Deterministic Gaussian elimination with partial pivoting."""
    n = len(b)
    mat = [row[:] + [b[i]] for i, row in enumerate(a)]
    for col in range(n):
        pivot_row = max(range(col, n), key=lambda r: abs(mat[r][col]))
        mat[col], mat[pivot_row] = mat[pivot_row], mat[col]
        piv = mat[col][col]
        if abs(piv) < 1e-12:
            continue
        for j in range(col, n + 1):
            mat[col][j] /= piv
        for r in range(n):
            if r == col:
                continue
            factor = mat[r][col]
            if factor == 0.0:
                continue
            for j in range(col, n + 1):
                mat[r][j] -= factor * mat[col][j]
    return [mat[i][n] for i in range(n)]


def _dist_from_samples(samples: list[float], line: float | None = None) -> tuple[float, float, float, float, float, float]:
    n = len(samples)
    if n == 0:
        return (0.0, 0.0, 0.0, 0.0, 1.0, 0.0)
    win = push = loss = 0
    if line is None:
        for v in samples:
            if v > 0:
                win += 1
            else:
                loss += 1
    else:
        for v in samples:
            diff = v - line
            if diff > 1e-9:
                win += 1
            elif abs(diff) <= 1e-9:
                push += 1
            else:
                loss += 1
    pw = win / n
    pp = push / n
    pl = loss / n
    er = pw + 0.5 * pp
    return (pw, 0.0, pp, 0.0, pl, er)


class BasketballRatingSimPlugin:
    name = "basketball_rating_sim"
    version = "2.0.0"
    sport_family = "basketball"

    def fit(
        self,
        training_matches: list[dict[str, Any]],
        *,
        as_of_cutoff: datetime,
        sport_config: dict[str, Any],
    ) -> FittedModel:
        cutoff = ensure_utc(as_of_cutoff)
        assert cutoff is not None

        default_avg_pts = float(sport_config.get("league_avg_ortg", 114.5))
        default_hc = float(sport_config.get("home_court_points", 2.6))
        half_life = float(sport_config.get("decay_half_life_days", 90.0))
        xi = math.log(2.0) / max(1.0, half_life)
        reg = float(sport_config.get("l2_regularization", 0.05)) * 20.0

        teams_set: set[str] = set()
        counts: dict[str, int] = {}
        data: list[tuple[str, str, float, float, float]] = []

        for m in training_matches:
            ht = str(m["home_team_id"])
            at = str(m["away_team_id"])
            hs = float(m["home_score"])
            asc = float(m["away_score"])
            ko = ensure_utc(m["kickoff_at"])
            assert ko is not None
            days_ago = max(0.0, (cutoff - ko).total_seconds() / 86400.0)
            w = math.exp(-xi * days_ago)
            teams_set.add(ht)
            teams_set.add(at)
            counts[ht] = counts.get(ht, 0) + 1
            counts[at] = counts.get(at, 0) + 1
            data.append((ht, at, hs, asc, w))

        teams = sorted(teams_set)
        n_teams = len(teams)
        if n_teams < 2 or not data:
            return FittedModel(
                plugin_name=self.name,
                model_version=self.version,
                sport_family=self.sport_family,
                as_of_cutoff=cutoff,
                n_training_matches=len(data),
                params={
                    "base_pts": default_avg_pts,
                    "home_court_pts": default_hc,
                    "off_rating": {},
                    "def_rating": {},
                    "pace_factor": {},
                    "residual_std": float(sport_config.get("score_std_dev", 11.8)),
                    "total_std": 16.5,
                    "quarter_training_matches": 0,
                },
                team_match_counts=counts,
            )

        idx = {t: i for i, t in enumerate(teams)}
        sum_w = sum(w for *_, w in data)
        mean_home = sum(w * hs for _, _, hs, _, w in data) / max(sum_w, 1e-9)
        mean_away = sum(w * asc for _, _, _, asc, w in data) / max(sum_w, 1e-9)
        base_pts = 0.5 * (mean_home + mean_away)
        hc_init = max(-2.0, min(8.0, mean_home - mean_away))

        # Weighted ridge regression:
        #   hs - base_pts = home_court/2 + off[h] + def[a]
        #   as - base_pts = -home_court/2 + off[a] + def[h]
        # Plus pace factor regression on (hs + as) / (2 * base_pts) - 1 = pace[h] + pace[a]
        dim = 1 + 2 * n_teams
        ata = [[0.0] * dim for _ in range(dim)]
        atb = [0.0] * dim
        for i in range(1, dim):
            ata[i][i] = reg
        ata[0][0] = 0.5

        p_ata = [[0.0] * n_teams for _ in range(n_teams)]
        p_atb = [0.0] * n_teams
        for i in range(n_teams):
            p_ata[i][i] = reg

        for ht, at, hs, asc, w in data:
            hi, ai = idx[ht], idx[at]
            # Home score observation
            r1 = [(0, 0.5), (1 + hi, 1.0), (1 + n_teams + ai, 1.0)]
            y1 = hs - base_pts
            for i1, v1 in r1:
                atb[i1] += w * v1 * y1
                for i2, v2 in r1:
                    ata[i1][i2] += w * v1 * v2
            # Away score observation
            r2 = [(0, -0.5), (1 + ai, 1.0), (1 + n_teams + hi, 1.0)]
            y2 = asc - base_pts
            for i1, v1 in r2:
                atb[i1] += w * v1 * y2
                for i2, v2 in r2:
                    ata[i1][i2] += w * v1 * v2

            # Pace deviation observation
            yp = ((hs + asc) / max(10.0, 2.0 * base_pts)) - 1.0
            for i1 in (hi, ai):
                p_atb[i1] += w * yp
                for i2 in (hi, ai):
                    p_ata[i1][i2] += w

        quarter_rows = [
            m for m in training_matches
            if all(m.get(f"{side}_q{q}_score") is not None for side in ("home", "away") for q in range(1, 5))
            and float(m.get("home_score") or 0) > 0
            and float(m.get("away_score") or 0) > 0
        ]
        quarter_home_shares: list[float] = []
        quarter_away_shares: list[float] = []
        if quarter_rows:
            home_totals = [sum(float(m[f"home_q{q}_score"]) for m in quarter_rows) for q in range(1, 5)]
            away_totals = [sum(float(m[f"away_q{q}_score"]) for m in quarter_rows) for q in range(1, 5)]
            home_all = sum(float(m["home_score"]) for m in quarter_rows)
            away_all = sum(float(m["away_score"]) for m in quarter_rows)
            quarter_home_shares = [value / home_all for value in home_totals]
            quarter_away_shares = [value / away_all for value in away_totals]

        sol = _solve_linear_system(ata, atb)
        p_sol = _solve_linear_system(p_ata, p_atb)

        home_court = max(-2.0, min(8.0, sol[0]))
        off_raw = sol[1 : 1 + n_teams]
        def_raw = sol[1 + n_teams : dim]
        off_mean = sum(off_raw) / n_teams
        def_mean = sum(def_raw) / n_teams
        off_map = {t: round(off_raw[i] - off_mean, 4) for i, t in enumerate(teams)}
        def_map = {t: round(def_raw[i] - def_mean, 4) for i, t in enumerate(teams)}
        pace_map = {t: round(max(-0.12, min(0.12, p_sol[i])), 5) for i, t in enumerate(teams)}

        # Estimate empirical spread/total residual std devs
        margin_sq = 0.0
        total_sq = 0.0
        for ht, at, hs, asc, w in data:
            eh = base_pts + 0.5 * home_court + off_map[ht] + def_map[at]
            ea = base_pts - 0.5 * home_court + off_map[at] + def_map[ht]
            margin_sq += w * ((hs - asc) - (eh - ea)) ** 2
            total_sq += w * ((hs + asc) - (eh + ea)) ** 2
        emp_margin_std = math.sqrt(margin_sq / max(sum_w, 1e-9)) if sum_w > 0 else float(sport_config.get("score_std_dev", 11.8))
        emp_total_std = math.sqrt(total_sq / max(sum_w, 1e-9)) if sum_w > 0 else 16.5

        return FittedModel(
            plugin_name=self.name,
            model_version=self.version,
            sport_family=self.sport_family,
            as_of_cutoff=cutoff,
            n_training_matches=len(data),
            params={
                "base_pts": round(base_pts, 4),
                "home_court_pts": round(home_court if n_teams >= 4 else hc_init, 4),
                "off_rating": off_map,
                "def_rating": def_map,
                "pace_factor": pace_map,
                "residual_std": round(max(8.0, min(18.0, emp_margin_std)), 4),
                "total_std": round(max(10.0, min(28.0, emp_total_std)), 4),
                "quarter_home_shares": quarter_home_shares,
                "quarter_away_shares": quarter_away_shares,
                "quarter_training_matches": len(quarter_rows),
            },
            team_match_counts=counts,
        )

    def predict_match(
        self,
        model: FittedModel,
        *,
        match: dict[str, Any],
        sport_config: dict[str, Any],
        home_news: TeamNewsAdjustment | None = None,
        away_news: TeamNewsAdjustment | None = None,
        seed: int = 0,
        reference_lines: dict[str, list[float]] | None = None,
    ) -> tuple[list[MarketPrediction], dict[str, Any]]:
        ht = str(match["home_team_id"])
        at = str(match["away_team_id"])

        base_pts = float(model.params["base_pts"])
        hc = float(model.params["home_court_pts"])
        h_off = float(model.params["off_rating"].get(ht, 0.0))
        h_def = float(model.params["def_rating"].get(ht, 0.0))
        a_off = float(model.params["off_rating"].get(at, 0.0))
        a_def = float(model.params["def_rating"].get(at, 0.0))
        h_pace = float(model.params["pace_factor"].get(ht, 0.0))
        a_pace = float(model.params["pace_factor"].get(at, 0.0))

        hn = home_news or TeamNewsAdjustment()
        an = away_news or TeamNewsAdjustment()

        pace_mult = (1.0 + 0.5 * (h_pace + a_pace)) * hn.pace_mult * an.pace_mult
        exp_home = (base_pts + 0.5 * hc + h_off + a_def) * pace_mult * hn.attack_mult * an.defense_mult
        exp_away = (base_pts - 0.5 * hc + a_off + h_def) * pace_mult * an.attack_mult * hn.defense_mult

        margin_std = float(model.params.get("residual_std", sport_config.get("score_std_dev", 11.8)))
        total_std = float(model.params.get("total_std", 16.5))
        # Decompose into common pace/game-flow component + independent team residual
        half_m = margin_std / math.sqrt(2.0)
        half_t = total_std / math.sqrt(2.0)
        common_std = math.sqrt(max(0.0, 0.5 * (half_t * half_t - half_m * half_m)))
        indep_std = math.sqrt(max(4.0, 0.5 * (half_t * half_t + half_m * half_m)))

        n_sims = int(sport_config.get("mc_simulations", 5000))
        reg_min = float(sport_config.get("reg_minutes", 48.0))
        ot_min = float(sport_config.get("ot_minutes", 5.0))
        ot_scale = ot_min / reg_min
        ot_std = max(2.0, indep_std * math.sqrt(ot_scale))

        rng = random.Random(seed)
        margins: list[float] = []
        totals: list[float] = []
        home_scores: list[float] = []
        away_scores: list[float] = []
        ot_count = 0

        for _ in range(n_sims):
            common = rng.gauss(0.0, common_std)
            hs = max(55, int(round(exp_home + common + rng.gauss(0.0, indep_std))))
            asc = max(55, int(round(exp_away + common + rng.gauss(0.0, indep_std))))
            # Simulate OT periods until tie is resolved
            went_ot = False
            ot_rounds = 0
            while hs == asc and ot_rounds < 5:
                went_ot = True
                ot_rounds += 1
                hs += max(0, int(round(exp_home * ot_scale + rng.gauss(0.0, ot_std))))
                asc += max(0, int(round(exp_away * ot_scale + rng.gauss(0.0, ot_std))))
            if hs == asc:
                # Deterministic tiebreak if still tied after 5OT
                if rng.random() < 0.5:
                    hs += 1
                else:
                    asc += 1
            if went_ot:
                ot_count += 1
            home_scores.append(float(hs))
            away_scores.append(float(asc))
            margins.append(float(hs - asc))
            totals.append(float(hs + asc))

        quarter_margins: list[list[float]] = [[] for _ in range(4)]
        quarter_totals: list[list[float]] = [[] for _ in range(4)]
        min_period_matches = int(sport_config.get("min_period_matches", 40))
        quarter_ready = int(model.params.get("quarter_training_matches", 0)) >= min_period_matches
        if quarter_ready:
            quarter_rng = random.Random(seed ^ 0x5EED5EED)
            home_shares = model.params["quarter_home_shares"]
            away_shares = model.params["quarter_away_shares"]
            for _ in range(n_sims):
                for quarter in range(4):
                    h_share = float(home_shares[quarter])
                    a_share = float(away_shares[quarter])
                    common_scale = math.sqrt(max(0.01, 0.5 * (h_share + a_share)))
                    common = quarter_rng.gauss(0.0, common_std * common_scale)
                    home_q = max(
                        0,
                        int(round(exp_home * h_share + common
                                  + quarter_rng.gauss(0.0, indep_std * math.sqrt(max(0.01, h_share))))),
                    )
                    away_q = max(
                        0,
                        int(round(exp_away * a_share + common
                                  + quarter_rng.gauss(0.0, indep_std * math.sqrt(max(0.01, a_share))))),
                    )
                    quarter_margins[quarter].append(float(home_q - away_q))
                    quarter_totals[quarter].append(float(home_q + away_q))

        expected_margin = sum(margins) / n_sims
        expected_total = sum(totals) / n_sims
        drivers = {
            "expected_home": round(exp_home, 2),
            "expected_away": round(exp_away, 2),
            "expected_margin": round(expected_margin, 2),
            "expected_total": round(expected_total, 2),
            "home_off": round(h_off, 2),
            "home_def": round(h_def, 2),
            "away_off": round(a_off, 2),
            "away_def": round(a_def, 2),
            "home_court_pts": round(hc, 2),
            "pace_mult": round(pace_mult, 4),
            "ot_rate": round(ot_count / n_sims, 4),
            "mc_simulations": n_sims,
            "seed": seed,
            "quarter_history_matches": int(model.params.get("quarter_training_matches", 0)),
            "home_news_events": list(hn.event_ids),
            "away_news_events": list(an.event_ids),
        }

        preds: list[MarketPrediction] = []
        jm = "mc_sim"
        enabled_markets = set(sport_config.get("markets", ["moneyline"]))

        if "moneyline" in enabled_markets:
            pw, phw, pp, phl, pl, er = _dist_from_samples(margins, None)
            preds.append(MarketPrediction("moneyline", "home", None, pw, jm, pw, phw, pp, phl, pl, er, drivers))
            preds.append(MarketPrediction("moneyline", "away", None, pl, jm, pl, 0.0, pp, 0.0, pw, 1.0 - er, drivers))

        if "quarter_markets" in enabled_markets and quarter_ready:
            total_offsets = [float(x) for x in sport_config.get("quarter_total_offsets", [-4.5, -2.5, 0.5, 2.5, 4.5])]
            for quarter, (q_margins, q_totals) in enumerate(zip(quarter_margins, quarter_totals), start=1):
                home_wins = sum(m > 0 for m in q_margins) / n_sims
                draws = sum(m == 0 for m in q_margins) / n_sims
                away_wins = 1.0 - home_wins - draws
                market = f"quarter_{quarter}_moneyline"
                for selection, probability in (("home", home_wins), ("draw", draws), ("away", away_wins)):
                    preds.append(MarketPrediction(market, selection, None, probability, jm, probability, 0.0, 0.0, 0.0, 1.0 - probability, probability, drivers))

                base_total = round(sum(q_totals) / n_sims)
                lines = sorted(
                    set(round(base_total + offset, 1) for offset in total_offsets)
                    | set((reference_lines or {}).get(f"quarter_{quarter}_totals", []))
                )
                for line in lines:
                    over = sum(total > line for total in q_totals) / n_sims
                    push = sum(total == line for total in q_totals) / n_sims
                    under = 1.0 - over - push
                    preds.append(MarketPrediction(
                        f"quarter_{quarter}_totals", "over", line, over + 0.5 * push,
                        jm, over, 0.0, push, 0.0, under, over + 0.5 * push, drivers,
                    ))
                    preds.append(MarketPrediction(
                        f"quarter_{quarter}_totals", "under", line, under + 0.5 * push,
                        jm, under, 0.0, push, 0.0, over, under + 0.5 * push, drivers,
                    ))

        if "spread" in enabled_markets:
            base_line = round((exp_away - exp_home) * 2.0) / 2.0
            offsets = [float(x) for x in sport_config.get("spread_offsets", [-4.5, 0.0, 4.5])]
            lines = sorted(set([round(base_line + off, 1) for off in offsets]) | set((reference_lines or {}).get("spread", [])))
            for lv in lines:
                # Home covers if (hs - asc) + lv > 0  <=> (hs - asc) > -lv
                pw, phw, pp, phl, pl, er = _dist_from_samples(margins, -lv)
                preds.append(MarketPrediction("spread", "home", lv, er, jm, pw, phw, pp, phl, pl, er, drivers))
                away_margins = [-m for m in margins]
                pw_a, phw_a, pp_a, phl_a, pl_a, er_a = _dist_from_samples(away_margins, lv)
                preds.append(MarketPrediction("spread", "away", round(-lv, 2), er_a, jm, pw_a, phw_a, pp_a, phl_a, pl_a, er_a, drivers))

        if "totals" in enabled_markets:
            base_tot = round(exp_home + exp_away)
            offsets = [float(x) for x in sport_config.get("total_offsets", [-3.5, 0.0, 3.5])]
            lines = sorted(set([round(base_tot + off, 1) for off in offsets]) | set((reference_lines or {}).get("totals", [])))
            for lv in lines:
                pw, phw, pp, phl, pl, er = _dist_from_samples(totals, lv)
                preds.append(MarketPrediction("totals", "over", lv, er, jm, pw, phw, pp, phl, pl, er, drivers))
                neg_totals = [-t for t in totals]
                pw_u, phw_u, pp_u, phl_u, pl_u, er_u = _dist_from_samples(neg_totals, -lv)
                preds.append(MarketPrediction("totals", "under", lv, er_u, jm, pw_u, phw_u, pp_u, phl_u, pl_u, er_u, drivers))

        if "team_total_home" in enabled_markets:
            base_h = round(exp_home)
            for off in (-3.5, 0.0, 3.5):
                lv = round(base_h + off, 1)
                pw, phw, pp, phl, pl, er = _dist_from_samples(home_scores, lv)
                preds.append(MarketPrediction("team_total_home", "over", lv, er, jm, pw, phw, pp, phl, pl, er, drivers))
                pw_u, phw_u, pp_u, phl_u, pl_u, er_u = _dist_from_samples([-s for s in home_scores], -lv)
                preds.append(MarketPrediction("team_total_home", "under", lv, er_u, jm, pw_u, phw_u, pp_u, phl_u, pl_u, er_u, drivers))

        if "team_total_away" in enabled_markets:
            base_a = round(exp_away)
            for off in (-3.5, 0.0, 3.5):
                lv = round(base_a + off, 1)
                pw, phw, pp, phl, pl, er = _dist_from_samples(away_scores, lv)
                preds.append(MarketPrediction("team_total_away", "over", lv, er, jm, pw, phw, pp, phl, pl, er, drivers))
                pw_u, phw_u, pp_u, phl_u, pl_u, er_u = _dist_from_samples([-s for s in away_scores], -lv)
                preds.append(MarketPrediction("team_total_away", "under", lv, er_u, jm, pw_u, phw_u, pp_u, phl_u, pl_u, er_u, drivers))

        return preds, drivers

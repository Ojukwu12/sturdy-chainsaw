"""Time-decayed Dixon-Coles football plugin with analytic scoreline grid.

Implemented in pure deterministic Python (zero heavy C deps so Vercel functions
stay well under the 250 MB serverless limit). Uses exact analytical log-likelihood
gradients + L-BFGS optimization with Armijo backtracking line search.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from ..as_of import TeamNewsAdjustment
from ..ids import ensure_utc
from .base import FittedModel, MarketPrediction


def _tau(x: int, y: int, lam: float, mu: float, rho: float) -> float:
    if x == 0 and y == 0:
        return 1.0 - lam * mu * rho
    if x == 0 and y == 1:
        return 1.0 + lam * rho
    if x == 1 and y == 0:
        return 1.0 + mu * rho
    if x == 1 and y == 1:
        return 1.0 - rho
    return 1.0


def _tau_derivs(x: int, y: int, lam: float, mu: float, rho: float) -> tuple[float, float, float]:
    """Return (d tau/d lam, d tau/d mu, d tau/d rho)."""
    if x == 0 and y == 0:
        return (-mu * rho, -lam * rho, -lam * mu)
    if x == 0 and y == 1:
        return (rho, 0.0, lam)
    if x == 1 and y == 0:
        return (0.0, rho, mu)
    if x == 1 and y == 1:
        return (0.0, 0.0, -1.0)
    return (0.0, 0.0, 0.0)


def _dot(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b))


def _lbfgs_minimize(
    func_and_grad,
    x0: list[float],
    bounds: list[tuple[float | None, float | None]],
    *,
    max_iter: int = 80,
    m: int = 6,
    tol: float = 1e-6,
) -> list[float]:
    """Deterministic L-BFGS with simple box projection and backtracking line search."""
    def clamp(vec: list[float]) -> list[float]:
        out = vec[:]
        for i, (lo, hi) in enumerate(bounds):
            if lo is not None and out[i] < lo:
                out[i] = lo
            if hi is not None and out[i] > hi:
                out[i] = hi
        return out

    x = clamp(x0)
    f, g = func_and_grad(x)
    s_hist: list[list[float]] = []
    y_hist: list[list[float]] = []
    rho_hist: list[float] = []
    n = len(x)

    for _ in range(max_iter):
        gnorm = math.sqrt(sum(v * v for v in g))
        if gnorm < tol:
            break

        # Two-loop recursion for H * g
        q = g[:]
        k = len(s_hist)
        alphas = [0.0] * k
        for i in range(k - 1, -1, -1):
            a = rho_hist[i] * _dot(s_hist[i], q)
            alphas[i] = a
            yi = y_hist[i]
            for j in range(n):
                q[j] -= a * yi[j]

        if k > 0:
            sy = _dot(s_hist[-1], y_hist[-1])
            yy = _dot(y_hist[-1], y_hist[-1])
            gamma = sy / yy if yy > 1e-18 else 1.0
        else:
            gamma = 1.0

        r = [gamma * v for v in q]
        for i in range(k):
            beta = rho_hist[i] * _dot(y_hist[i], r)
            si = s_hist[i]
            ai = alphas[i]
            for j in range(n):
                r[j] += si[j] * (ai - beta)

        d = [-v for v in r]
        if _dot(d, g) >= 0.0:
            d = [-v for v in g]

        step = 1.0
        dg = _dot(d, g)
        accepted = False
        x_new = x
        f_new = f
        g_new = g
        for _ls in range(25):
            cand = clamp([x[j] + step * d[j] for j in range(n)])
            fc, gc = func_and_grad(cand)
            if math.isfinite(fc) and fc <= f + 1e-4 * step * dg:
                x_new, f_new, g_new = cand, fc, gc
                accepted = True
                break
            step *= 0.5
        if not accepted:
            break

        s = [x_new[j] - x[j] for j in range(n)]
        y = [g_new[j] - g[j] for j in range(n)]
        sy = _dot(s, y)
        if sy > 1e-12:
            if len(s_hist) == m:
                s_hist.pop(0)
                y_hist.pop(0)
                rho_hist.pop(0)
            s_hist.append(s)
            y_hist.append(y)
            rho_hist.append(1.0 / sy)

        dx = math.sqrt(sum(v * v for v in s))
        x, f, g = x_new, f_new, g_new
        if dx < 1e-8:
            break

    return x


def _settle_margin_value(margin: float) -> float:
    """Return fractional return in [0.0, 1.0] for a single-line settlement."""
    if margin > 1e-9:
        return 1.0
    if abs(margin) <= 1e-9:
        return 0.5  # push
    return 0.0


def _split_quarter_line(line: float) -> tuple[float, float] | None:
    """Return two half-stake lines for .25/.75 quarter lines, else None."""
    frac = abs(line) - math.floor(abs(line))
    if abs(frac - 0.25) < 1e-6 or abs(frac - 0.75) < 1e-6:
        return (round(line - 0.25, 2), round(line + 0.25, 2))
    return None


def _derive_line_distribution(
    grid: list[list[float]],
    line: float,
    margin_fn,
) -> tuple[float, float, float, float, float, float]:
    """Return (prob_win, prob_half_win, prob_push, prob_half_loss, prob_loss, expected_return)."""
    split = _split_quarter_line(line)
    p_win = p_hw = p_push = p_hl = p_loss = 0.0
    for i, row in enumerate(grid):
        for j, p in enumerate(row):
            if split is None:
                m = margin_fn(i, j, line)
                if m > 1e-9:
                    p_win += p
                elif abs(m) <= 1e-9:
                    p_push += p
                else:
                    p_loss += p
            else:
                l1, l2 = split
                r1 = _settle_margin_value(margin_fn(i, j, l1))
                r2 = _settle_margin_value(margin_fn(i, j, l2))
                avg = 0.5 * (r1 + r2)
                if avg > 0.99:
                    p_win += p
                elif avg > 0.70:
                    p_hw += p
                elif avg > 0.45:
                    p_push += p
                elif avg > 0.20:
                    p_hl += p
                else:
                    p_loss += p
    expected_return = p_win * 1.0 + p_hw * 0.75 + p_push * 0.5 + p_hl * 0.25
    return (p_win, p_hw, p_push, p_hl, p_loss, expected_return)


def build_scoreline_grid(lam: float, mu: float, rho: float, max_goals: int = 12) -> list[list[float]]:
    """Build normalized Dixon-Coles joint scoreline probability grid (sum == 1.0)."""
    lam = max(0.05, min(8.0, lam))
    mu = max(0.05, min(8.0, mu))

    # Precompute Poisson PMFs up to max_goals
    p_home = [math.exp(-lam)]
    p_away = [math.exp(-mu)]
    for k in range(1, max_goals + 1):
        p_home.append(p_home[-1] * lam / k)
        p_away.append(p_away[-1] * mu / k)

    # Guard rho so tau >= 0 for all four low-score cells
    rho_min = max(-1.0 / (lam * mu) + 1e-4, -0.35) if lam * mu > 0 else -0.35
    rho_max_candidates = [0.35, 1.0]
    if lam * mu > 0:
        rho_max_candidates.append(1.0 / (lam * mu) - 1e-4)
    if lam > 0:
        rho_min = max(rho_min, -1.0 / lam + 1e-4)
    if mu > 0:
        rho_min = max(rho_min, -1.0 / mu + 1e-4)
    rho_safe = max(rho_min, min(min(rho_max_candidates), rho))

    grid: list[list[float]] = []
    total = 0.0
    for i in range(max_goals + 1):
        row: list[float] = []
        for j in range(max_goals + 1):
            t = _tau(i, j, lam, mu, rho_safe)
            val = max(0.0, p_home[i] * p_away[j] * t)
            row.append(val)
            total += val
        grid.append(row)

    if total <= 0.0:
        raise ValueError("Dixon-Coles grid collapsed to zero probability mass")
    inv_total = 1.0 / total
    return [[cell * inv_total for cell in row] for row in grid]


def _poisson_over_under(mean: float, line: float) -> tuple[float, float, float]:
    """Return over, push, under probabilities for a discrete Poisson total."""
    if mean <= 0.0:
        return (0.0, 1.0, 0.0) if line == 0.0 else (0.0, 0.0, 1.0)
    max_value = max(40, int(mean + 12.0 * math.sqrt(mean) + 10))
    probabilities = [math.exp(-mean)]
    for k in range(1, max_value + 1):
        probabilities.append(probabilities[-1] * mean / k)
    over = sum(probabilities[k] for k in range(max_value + 1) if k > line)
    push = sum(probabilities[k] for k in range(max_value + 1) if k == line)
    under = max(0.0, 1.0 - over - push)
    return over, push, under


class FootballDixonColesPlugin:
    name = "football_dixon_coles"
    version = "2.0.0"
    sport_family = "football"

    def fit(
        self,
        training_matches: list[dict[str, Any]],
        *,
        as_of_cutoff: datetime,
        sport_config: dict[str, Any],
    ) -> FittedModel:
        cutoff = ensure_utc(as_of_cutoff)
        assert cutoff is not None

        teams_set: set[str] = set()
        counts: dict[str, int] = {}
        data: list[tuple[str, str, int, int, float]] = []

        half_life = float(sport_config.get("decay_half_life_days", 180.0))
        xi = math.log(2.0) / max(1.0, half_life)

        for m in training_matches:
            ht = str(m["home_team_id"])
            at = str(m["away_team_id"])
            hs = int(m["home_score"])
            asc = int(m["away_score"])
            ko = ensure_utc(m["kickoff_at"])
            assert ko is not None
            days_ago = max(0.0, (cutoff - ko).total_seconds() / 86400.0)
            w = math.exp(-xi * days_ago)
            teams_set.add(ht)
            teams_set.add(at)
            counts[ht] = counts.get(ht, 0) + 1
            counts[at] = counts.get(at, 0) + 1
            data.append((ht, at, hs, asc, w))

        half_rows = [
            m for m in training_matches
            if m.get("home_half_score") is not None
            and m.get("away_half_score") is not None
            and m.get("home_score") is not None
            and m.get("away_score") is not None
        ]
        half_home_total = sum(int(m["home_score"]) for m in half_rows)
        half_away_total = sum(int(m["away_score"]) for m in half_rows)
        half_home_share = (
            sum(int(m["home_half_score"]) for m in half_rows) / half_home_total
            if half_home_total else None
        )
        half_away_share = (
            sum(int(m["away_half_score"]) for m in half_rows) / half_away_total
            if half_away_total else None
        )
        if half_home_share is not None:
            half_home_share = max(0.1, min(0.8, half_home_share))
        if half_away_share is not None:
            half_away_share = max(0.1, min(0.8, half_away_share))
        corner_rows = [
            m for m in training_matches
            if m.get("home_corners") is not None and m.get("away_corners") is not None
        ]
        first_half_corner_rows = [
            m for m in training_matches
            if m.get("home_first_half_corners") is not None
            and m.get("away_first_half_corners") is not None
        ]
        corner_home_mean = (
            sum(float(m["home_corners"]) for m in corner_rows) / len(corner_rows)
            if corner_rows else None
        )
        corner_away_mean = (
            sum(float(m["away_corners"]) for m in corner_rows) / len(corner_rows)
            if corner_rows else None
        )
        first_half_corner_mean = (
            sum(float(m["home_first_half_corners"]) + float(m["away_first_half_corners"])
                for m in first_half_corner_rows) / len(first_half_corner_rows)
            if first_half_corner_rows else None
        )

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
                    "intercept": math.log(1.25),
                    "home_adv": 0.25,
                    "rho": -0.05,
                    "attack": {},
                    "defense": {},
                    "league_avg_goals": 1.35,
                    "half_training_matches": len(half_rows),
                    "half_home_share": half_home_share,
                    "half_away_share": half_away_share,
                    "corner_training_matches": len(corner_rows),
                    "corner_home_mean": corner_home_mean,
                    "corner_away_mean": corner_away_mean,
                    "first_half_corner_training_matches": len(first_half_corner_rows),
                    "first_half_corner_mean": first_half_corner_mean,
                },
                team_match_counts=counts,
            )

        team_idx = {t: i for i, t in enumerate(teams)}
        indexed_data = [(team_idx[ht], team_idx[at], hs, asc, w) for ht, at, hs, asc, w in data]

        sum_w = sum(w for *_, w in indexed_data)
        avg_home = sum(w * hs for _, _, hs, _, w in indexed_data) / max(sum_w, 1e-9)
        avg_away = sum(w * asc for _, _, _, asc, w in indexed_data) / max(sum_w, 1e-9)
        init_mu = math.log(max(0.2, avg_away))
        init_ha = math.log(max(0.2, avg_home)) - init_mu

        l2_reg = float(sport_config.get("l2_regularization", 0.015)) * max(1.0, sum_w / 100.0)
        rho_lo, rho_hi = sport_config.get("rho_bounds", [-0.25, 0.25])

        # Parameter vector: [intercept, home_adv, rho, att_0..att_{n-1}, def_0..def_{n-1}]
        dim = 3 + 2 * n_teams
        x0 = [init_mu, init_ha, -0.03] + [0.0] * (2 * n_teams)
        bounds: list[tuple[float | None, float | None]] = [
            (-1.5, 2.0),
            (-0.5, 1.0),
            (float(rho_lo), float(rho_hi)),
        ] + [(-2.0, 2.0)] * (2 * n_teams)

        def nll_and_grad(x: list[float]) -> tuple[float, list[float]]:
            mu_base = x[0]
            ha = x[1]
            rho = x[2]
            att = x[3 : 3 + n_teams]
            dfn = x[3 + n_teams : dim]

            grad = [0.0] * dim
            nll = 0.0
            for hi, ai, hs, asc, w in indexed_data:
                eta_h = max(-3.0, min(3.0, mu_base + ha + att[hi] + dfn[ai]))
                eta_a = max(-3.0, min(3.0, mu_base + att[ai] + dfn[hi]))
                lam = math.exp(eta_h)
                mu = math.exp(eta_a)
                t_val = _tau(hs, asc, lam, mu, rho)
                if t_val <= 1e-8:
                    return 1e12, [0.0] * dim

                # Negative weighted Poisson + tau log-likelihood (ignoring constant log(x!))
                nll -= w * (hs * eta_h - lam + asc * eta_a - mu + math.log(t_val))

                d_tau_lam, d_tau_mu, d_tau_rho = _tau_derivs(hs, asc, lam, mu, rho)
                g_eta_h = -w * ((hs - lam) + (d_tau_lam / t_val) * lam)
                g_eta_a = -w * ((asc - mu) + (d_tau_mu / t_val) * mu)
                g_rho = -w * (d_tau_rho / t_val)

                grad[0] += g_eta_h + g_eta_a
                grad[1] += g_eta_h
                grad[2] += g_rho
                grad[3 + hi] += g_eta_h
                grad[3 + n_teams + ai] += g_eta_h
                grad[3 + ai] += g_eta_a
                grad[3 + n_teams + hi] += g_eta_a

            # L2 shrinkage on attack/defense + soft identifiability penalty sum(att)=0, sum(def)=0
            att_mean = sum(att) / n_teams
            def_mean = sum(dfn) / n_teams
            id_pen = 50.0 * (att_mean * att_mean + def_mean * def_mean)
            nll += id_pen
            for i in range(n_teams):
                nll += 0.5 * l2_reg * (att[i] * att[i] + dfn[i] * dfn[i])
                grad[3 + i] += l2_reg * att[i] + (100.0 * att_mean / n_teams)
                grad[3 + n_teams + i] += l2_reg * dfn[i] + (100.0 * def_mean / n_teams)

            # Tiny ridge on rho for numerical stability
            nll += 0.5 * 1.0 * rho * rho
            grad[2] += 1.0 * rho
            return nll, grad

        sol = _lbfgs_minimize(nll_and_grad, x0, bounds, max_iter=90, tol=1e-5)
        att_raw = sol[3 : 3 + n_teams]
        def_raw = sol[3 + n_teams : dim]
        att_mean = sum(att_raw) / n_teams
        def_mean = sum(def_raw) / n_teams

        intercept = sol[0] + att_mean + def_mean
        home_adv = sol[1]
        rho = sol[2]
        attack_map = {t: round(att_raw[i] - att_mean, 6) for i, t in enumerate(teams)}
        defense_map = {t: round(def_raw[i] - def_mean, 6) for i, t in enumerate(teams)}

        return FittedModel(
            plugin_name=self.name,
            model_version=self.version,
            sport_family=self.sport_family,
            as_of_cutoff=cutoff,
            n_training_matches=len(data),
            params={
                "intercept": round(intercept, 6),
                "home_adv": round(home_adv, 6),
                "rho": round(rho, 6),
                "attack": attack_map,
                "defense": defense_map,
                "league_avg_goals": round(0.5 * (avg_home + avg_away), 4),
                "half_training_matches": len(half_rows),
                "half_home_share": half_home_share,
                "half_away_share": half_away_share,
                "corner_training_matches": len(corner_rows),
                "corner_home_mean": corner_home_mean,
                "corner_away_mean": corner_away_mean,
                "first_half_corner_training_matches": len(first_half_corner_rows),
                "first_half_corner_mean": first_half_corner_mean,
            },
            team_match_counts=counts,
        )

    def _team_ratings(
        self,
        model: FittedModel,
        team_id: str,
        sport_config: dict[str, Any],
    ) -> tuple[float, float, int]:
        prior_matches = float(sport_config.get("promoted_team_prior_matches", 6))
        att_prior = float(sport_config.get("promoted_team_attack_prior", -0.20))
        def_prior = float(sport_config.get("promoted_team_defense_prior", 0.20))
        n = model.team_match_counts.get(team_id, 0)
        if team_id not in model.params["attack"]:
            return att_prior, def_prior, 0
        raw_att = float(model.params["attack"][team_id])
        raw_def = float(model.params["defense"][team_id])
        if n < prior_matches:
            w = n / prior_matches
            return w * raw_att + (1.0 - w) * att_prior, w * raw_def + (1.0 - w) * def_prior, n
        return raw_att, raw_def, n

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
        h_att, h_def, h_n = self._team_ratings(model, ht, sport_config)
        a_att, a_def, a_n = self._team_ratings(model, at, sport_config)

        intercept = float(model.params["intercept"])
        home_adv = float(model.params["home_adv"])
        rho = float(model.params["rho"])

        lam = math.exp(max(-2.5, min(2.5, intercept + home_adv + h_att + a_def)))
        mu = math.exp(max(-2.5, min(2.5, intercept + a_att + h_def)))

        hn = home_news or TeamNewsAdjustment()
        an = away_news or TeamNewsAdjustment()
        lam *= hn.attack_mult * an.defense_mult
        mu *= an.attack_mult * hn.defense_mult

        max_goals = int(sport_config.get("grid_max_goals", 12))
        grid = build_scoreline_grid(lam, mu, rho, max_goals=max_goals)
        grid_sum = sum(sum(r) for r in grid)

        drivers = {
            "lambda_home": round(lam, 4),
            "lambda_away": round(mu, 4),
            "home_attack": round(h_att, 4),
            "home_defense": round(h_def, 4),
            "away_attack": round(a_att, 4),
            "away_defense": round(a_def, 4),
            "home_adv": round(home_adv, 4),
            "rho": round(rho, 4),
            "home_matches": h_n,
            "away_matches": a_n,
            "home_news_events": list(hn.event_ids),
            "away_news_events": list(an.event_ids),
            "grid_sum": round(grid_sum, 10),
            "half_history_matches": int(model.params.get("half_training_matches", 0)),
            "corner_history_matches": int(model.params.get("corner_training_matches", 0)),
            "first_half_corner_history_matches": int(model.params.get("first_half_corner_training_matches", 0)),
        }

        preds: list[MarketPrediction] = []
        jm = "dc_grid"
        enabled_markets = set(sport_config.get("markets", ["1x2"]))

        p_home = sum(grid[i][j] for i in range(max_goals + 1) for j in range(max_goals + 1) if i > j)
        p_draw = sum(grid[i][j] for i in range(max_goals + 1) for j in range(max_goals + 1) if i == j)
        p_away = sum(grid[i][j] for i in range(max_goals + 1) for j in range(max_goals + 1) if i < j)

        if "1x2" in enabled_markets:
            for sel, p in (("home", p_home), ("draw", p_draw), ("away", p_away)):
                preds.append(MarketPrediction("1x2", sel, None, p, jm, p, 0.0, 0.0, 0.0, 1.0 - p, p, drivers))

        if "double_chance" in enabled_markets:
            for sel, p in (("1X", p_home + p_draw), ("12", p_home + p_away), ("X2", p_draw + p_away)):
                preds.append(MarketPrediction("double_chance", sel, None, p, jm, p, 0.0, 0.0, 0.0, 1.0 - p, p, drivers))

        if "btts" in enabled_markets:
            p_yes = sum(grid[i][j] for i in range(1, max_goals + 1) for j in range(1, max_goals + 1))
            p_no = 1.0 - p_yes
            preds.append(MarketPrediction("btts", "yes", None, p_yes, jm, p_yes, 0.0, 0.0, 0.0, p_no, p_yes, drivers))
            preds.append(MarketPrediction("btts", "no", None, p_no, jm, p_no, 0.0, 0.0, 0.0, p_yes, p_no, drivers))

        if "clean_sheet_home" in enabled_markets:
            p_yes = sum(grid[i][0] for i in range(max_goals + 1))
            preds.append(MarketPrediction("clean_sheet_home", "yes", None, p_yes, jm, p_yes, 0.0, 0.0, 0.0, 1.0 - p_yes, p_yes, drivers))
            preds.append(MarketPrediction("clean_sheet_home", "no", None, 1.0 - p_yes, jm, 1.0 - p_yes, 0.0, 0.0, 0.0, p_yes, 1.0 - p_yes, drivers))

        if "clean_sheet_away" in enabled_markets:
            p_yes = sum(grid[0][j] for j in range(max_goals + 1))
            preds.append(MarketPrediction("clean_sheet_away", "yes", None, p_yes, jm, p_yes, 0.0, 0.0, 0.0, 1.0 - p_yes, p_yes, drivers))
            preds.append(MarketPrediction("clean_sheet_away", "no", None, 1.0 - p_yes, jm, 1.0 - p_yes, 0.0, 0.0, 0.0, p_yes, 1.0 - p_yes, drivers))

        if "totals" in enabled_markets:
            lines = sorted(set(float(x) for x in sport_config.get("total_lines", [2.5])) | set((reference_lines or {}).get("totals", [])))
            for lv in lines:
                pw, phw, pp, phl, pl, er = _derive_line_distribution(grid, lv, lambda i, j, l: (i + j) - l)
                preds.append(MarketPrediction("totals", "over", lv, er, jm, pw, phw, pp, phl, pl, er, drivers))
                pw_u, phw_u, pp_u, phl_u, pl_u, er_u = _derive_line_distribution(grid, lv, lambda i, j, l: l - (i + j))
                preds.append(MarketPrediction("totals", "under", lv, er_u, jm, pw_u, phw_u, pp_u, phl_u, pl_u, er_u, drivers))

        min_period_matches = int(sport_config.get("min_period_matches", 30))
        if (
            int(model.params.get("half_training_matches", 0)) >= min_period_matches
            and model.params.get("half_home_share") is not None
            and model.params.get("half_away_share") is not None
        ):
            h_share = float(model.params["half_home_share"])
            a_share = float(model.params["half_away_share"])
            first_grid = build_scoreline_grid(lam * h_share, mu * a_share, rho, max_goals=max_goals)
            second_grid = build_scoreline_grid(lam * (1.0 - h_share), mu * (1.0 - a_share), rho, max_goals=max_goals)
            for market, half_grid in (("first_half_totals", first_grid), ("second_half_totals", second_grid)):
                lines = sorted(set(float(x) for x in sport_config.get("half_total_lines", [0.5, 1.5, 2.5])))
                for lv in lines:
                    pw, phw, pp, phl, pl, er = _derive_line_distribution(
                        half_grid, lv, lambda i, j, l: (i + j) - l
                    )
                    preds.append(MarketPrediction(market, "over", lv, er, jm, pw, phw, pp, phl, pl, er, drivers))
                    pw_u, phw_u, pp_u, phl_u, pl_u, er_u = _derive_line_distribution(
                        half_grid, lv, lambda i, j, l: l - (i + j)
                    )
                    preds.append(MarketPrediction(market, "under", lv, er_u, jm, pw_u, phw_u, pp_u, phl_u, pl_u, er_u, drivers))

        if int(model.params.get("corner_training_matches", 0)) >= min_period_matches:
            mean_corners = float(model.params["corner_home_mean"]) + float(model.params["corner_away_mean"])
            for lv in sport_config.get("corners_total_lines", [7.5, 8.5, 9.5, 10.5, 11.5]):
                over, push, under = _poisson_over_under(mean_corners, float(lv))
                preds.append(MarketPrediction("corners_totals", "over", float(lv), over + 0.5 * push, "marginal_fallback", over, 0.0, push, 0.0, under, over + 0.5 * push, drivers))
                preds.append(MarketPrediction("corners_totals", "under", float(lv), under + 0.5 * push, "marginal_fallback", under, 0.0, push, 0.0, over, under + 0.5 * push, drivers))

        if int(model.params.get("first_half_corner_training_matches", 0)) >= min_period_matches:
            mean_corners = float(model.params["first_half_corner_mean"])
            for lv in sport_config.get("first_half_corners_total_lines", [3.5, 4.5, 5.5]):
                over, push, under = _poisson_over_under(mean_corners, float(lv))
                preds.append(MarketPrediction("first_half_corners_totals", "over", float(lv), over + 0.5 * push, "marginal_fallback", over, 0.0, push, 0.0, under, over + 0.5 * push, drivers))
                preds.append(MarketPrediction("first_half_corners_totals", "under", float(lv), under + 0.5 * push, "marginal_fallback", under, 0.0, push, 0.0, over, under + 0.5 * push, drivers))

        if "team_total_home" in enabled_markets:
            for lv in sport_config.get("team_total_lines", [0.5, 1.5, 2.5]):
                lv_f = float(lv)
                pw, phw, pp, phl, pl, er = _derive_line_distribution(grid, lv_f, lambda i, j, l: i - l)
                preds.append(MarketPrediction("team_total_home", "over", lv_f, er, jm, pw, phw, pp, phl, pl, er, drivers))
                pw_u, phw_u, pp_u, phl_u, pl_u, er_u = _derive_line_distribution(grid, lv_f, lambda i, j, l: l - i)
                preds.append(MarketPrediction("team_total_home", "under", lv_f, er_u, jm, pw_u, phw_u, pp_u, phl_u, pl_u, er_u, drivers))

        if "team_total_away" in enabled_markets:
            for lv in sport_config.get("team_total_lines", [0.5, 1.5, 2.5]):
                lv_f = float(lv)
                pw, phw, pp, phl, pl, er = _derive_line_distribution(grid, lv_f, lambda i, j, l: j - l)
                preds.append(MarketPrediction("team_total_away", "over", lv_f, er, jm, pw, phw, pp, phl, pl, er, drivers))
                pw_u, phw_u, pp_u, phl_u, pl_u, er_u = _derive_line_distribution(grid, lv_f, lambda i, j, l: l - j)
                preds.append(MarketPrediction("team_total_away", "under", lv_f, er_u, jm, pw_u, phw_u, pp_u, phl_u, pl_u, er_u, drivers))

        if "asian_handicap" in enabled_markets:
            ah_lines = sorted(set(float(x) for x in sport_config.get("ah_lines", [-0.5, 0.0, 0.5])) | set((reference_lines or {}).get("asian_handicap", [])))
            for lv in ah_lines:
                pw, phw, pp, phl, pl, er = _derive_line_distribution(grid, lv, lambda i, j, l: (i - j) + l)
                preds.append(MarketPrediction("asian_handicap", "home", lv, er, jm, pw, phw, pp, phl, pl, er, drivers))
                # Away line is the mirrored -lv
                pw_a, phw_a, pp_a, phl_a, pl_a, er_a = _derive_line_distribution(grid, -lv, lambda i, j, l: (j - i) + l)
                preds.append(MarketPrediction("asian_handicap", "away", round(-lv, 2), er_a, jm, pw_a, phw_a, pp_a, phl_a, pl_a, er_a, drivers))

        if "correct_score" in enabled_markets:
            cs_cap = int(sport_config.get("correct_score_cap", 5))
            for i in range(cs_cap + 1):
                for j in range(cs_cap + 1):
                    p = grid[i][j]
                    preds.append(MarketPrediction("correct_score", f"{i}-{j}", None, p, jm, p, 0.0, 0.0, 0.0, 1.0 - p, p, drivers))

        return preds, drivers

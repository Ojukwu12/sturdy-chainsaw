"""Vig-removal methods: Proportional, Power, and Shin (2-way and n-way)."""

from __future__ import annotations

import math


def implied_probabilities(decimal_odds: list[float]) -> list[float]:
    if not decimal_odds or any(o <= 1.0 for o in decimal_odds):
        raise ValueError("All decimal odds must be strictly greater than 1.0")
    return [1.0 / float(o) for o in decimal_odds]


def vig_margin(decimal_odds: list[float]) -> float:
    """Return bookmaker overround (sum(1/odds) - 1.0)."""
    return sum(implied_probabilities(decimal_odds)) - 1.0


def remove_vig_proportional(decimal_odds: list[float]) -> list[float]:
    raw = implied_probabilities(decimal_odds)
    total = sum(raw)
    return [p / total for p in raw]


def remove_vig_power(decimal_odds: list[float]) -> list[float]:
    """Solve sum((1/o_i)^k) = 1.0 for k via bisection."""
    raw = implied_probabilities(decimal_odds)
    overround = sum(raw)
    if abs(overround - 1.0) <= 1e-10:
        return raw[:]

    def f(k: float) -> float:
        return sum(p ** k for p in raw) - 1.0

    lo, hi = 0.05, 10.0
    if f(lo) < 0.0:
        lo = 1e-4
    if f(hi) > 0.0:
        hi = 50.0
    # f is strictly decreasing in k since 0 < p < 1
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        val = f(mid)
        if abs(val) < 1e-12:
            lo = hi = mid
            break
        if val > 0.0:
            lo = mid
        else:
            hi = mid
    k_star = 0.5 * (lo + hi)
    probs = [p ** k_star for p in raw]
    s = sum(probs)
    return [p / s for p in probs]


def remove_vig_shin(decimal_odds: list[float]) -> list[float]:
    """Generalized Shin (1992/1993) vig-removal solver for 2-way and n-way markets."""
    raw = implied_probabilities(decimal_odds)
    total = sum(raw)
    n = len(raw)
    if n < 2 or total <= 1.0 + 1e-10:
        return remove_vig_proportional(decimal_odds)

    # Exact closed-form for 2-way market
    if n == 2:
        p1, p2 = raw
        z = (total - 1.0) / (total - (p1 - p2) ** 2 / total) if total > 0 else 0.0
        z = max(0.0, min(0.9999, z))
        probs = [
            (math.sqrt(z * z + 4.0 * (1.0 - z) * (p * p / total)) - z) / (2.0 * (1.0 - z))
            for p in raw
        ]
        s = sum(probs)
        return [p / s for p in probs]

    # General n-way bisection on insider fraction z in [0, 0.99]
    def shin_probs(z: float) -> list[float]:
        return [
            (math.sqrt(z * z + 4.0 * (1.0 - z) * (p * p / total)) - z) / (2.0 * (1.0 - z))
            for p in raw
        ]

    lo, hi = 0.0, 0.99
    for _ in range(80):
        mid = 0.5 * (lo + hi)
        s = sum(shin_probs(mid))
        if abs(s - 1.0) < 1e-12:
            lo = hi = mid
            break
        if s > 1.0:
            lo = mid
        else:
            hi = mid
    probs = shin_probs(0.5 * (lo + hi))
    s = sum(probs)
    return [p / s for p in probs]


def remove_vig(decimal_odds: list[float], method: str) -> list[float]:
    m = method.lower()
    if m == "proportional":
        return remove_vig_proportional(decimal_odds)
    if m == "power":
        return remove_vig_power(decimal_odds)
    if m == "shin":
        return remove_vig_shin(decimal_odds)
    raise ValueError(f"Unknown vig removal method: {method!r}")

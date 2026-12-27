"""Shared sport-agnostic model plugin interfaces and output contracts."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ..as_of import TeamNewsAdjustment


@dataclass(frozen=True)
class MarketPrediction:
    market: str
    selection: str
    line_value: float | None
    probability: float
    joint_method: str
    prob_win: float | None = None
    prob_half_win: float | None = None
    prob_push: float | None = None
    prob_half_loss: float | None = None
    prob_loss: float | None = None
    expected_return: float | None = None
    drivers: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FittedModel:
    plugin_name: str
    model_version: str
    sport_family: str
    as_of_cutoff: datetime
    n_training_matches: int
    params: dict[str, Any]
    team_match_counts: dict[str, int]


class SportModelPlugin(Protocol):
    name: str
    version: str
    sport_family: str

    def fit(
        self,
        training_matches: list[dict[str, Any]],
        *,
        as_of_cutoff: datetime,
        sport_config: dict[str, Any],
    ) -> FittedModel:
        ...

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
        ...

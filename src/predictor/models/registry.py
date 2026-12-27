"""Sport model plugin registry."""

from __future__ import annotations

from .base import SportModelPlugin
from .basketball_rating_sim import BasketballRatingSimPlugin
from .football_dixon_coles import FootballDixonColesPlugin

_PLUGINS: dict[str, SportModelPlugin] = {
    FootballDixonColesPlugin.name: FootballDixonColesPlugin(),
    BasketballRatingSimPlugin.name: BasketballRatingSimPlugin(),
}


def get_plugin(name: str) -> SportModelPlugin:
    if name not in _PLUGINS:
        raise KeyError(f"Unknown model plugin: {name!r}. Available: {sorted(_PLUGINS)}")
    return _PLUGINS[name]


def list_plugins() -> list[str]:
    return sorted(_PLUGINS)

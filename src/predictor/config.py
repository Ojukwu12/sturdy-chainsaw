"""Configuration loader, canonical config_hash computation, and runtime settings."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

load_dotenv()


def _canonical_json(data: Any) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def compute_config_hash(config: dict[str, Any]) -> str:
    """Return a deterministic SHA-256 hash of the frozen modeling/governance config."""
    # Exclude mutable operational flags like leagues[*].enabled from the modeling config hash
    hashable = json.loads(json.dumps(config))
    if isinstance(hashable.get("leagues"), list):
        for lg in hashable["leagues"]:
            if isinstance(lg, dict):
                lg.pop("enabled", None)
    digest = hashlib.sha256(_canonical_json(hashable).encode("utf-8")).hexdigest()
    return digest[:16]


def resolve_config_path(path: str | Path | None = None) -> Path:
    if path is not None:
        return Path(path)
    env_path = os.getenv("CONFIG_PATH")
    if env_path:
        return Path(env_path)
    here = Path(__file__).resolve()
    for candidate in (Path.cwd() / "config.yaml", here.parents[2] / "config.yaml", here.parents[3] / "config.yaml"):
        if candidate.exists():
            return candidate
    return Path("config.yaml")


@dataclass(frozen=True)
class AppConfig:
    raw: dict[str, Any]
    config_hash: str
    path: Path

    @property
    def governance(self) -> dict[str, Any]:
        return self.raw["governance"]

    @property
    def clv(self) -> dict[str, Any]:
        return self.raw["clv"]

    @property
    def team_news(self) -> dict[str, Any]:
        return self.raw["team_news"]

    @property
    def backtest(self) -> dict[str, Any]:
        return self.raw["backtest"]

    @property
    def odds_api(self) -> dict[str, Any]:
        return self.raw["odds_api"]

    def sport(self, sport_family: str) -> dict[str, Any]:
        if sport_family not in self.raw["sports"]:
            raise KeyError(f"Unknown sport_family: {sport_family}")
        return self.raw["sports"][sport_family]

    def league_entry(self, league_code: str) -> dict[str, Any]:
        for lg in self.raw.get("leagues", []):
            if lg["league_code"] == league_code:
                return lg
        raise KeyError(f"Unknown league_code in config.yaml: {league_code}")


def load_config(path: str | Path | None = None) -> AppConfig:
    cfg_path = resolve_config_path(path)
    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh)
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid config.yaml at {cfg_path}")
    return AppConfig(raw=raw, config_hash=compute_config_hash(raw), path=cfg_path)


def get_database_url() -> str:
    database_url = os.getenv("DATABASE_URL", "").strip()
    if database_url:
        return database_url
    if os.getenv("GITHUB_ACTIONS", "").lower() == "true":
        raise RuntimeError(
            "DATABASE_URL is required in GitHub Actions; configure the DATABASE_URL repository secret."
        )
    return "sqlite:///./predictor_dev.db"


def get_access_token() -> str:
    return os.getenv("APP_ACCESS_TOKEN", "")

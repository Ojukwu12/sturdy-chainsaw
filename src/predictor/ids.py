"""Deterministic UUIDv5, canonical team/match IDs, and timestamp utilities."""

from __future__ import annotations

import hashlib
import re
import uuid
from datetime import datetime, timezone
from typing import Any

NAMESPACE_PREDICTOR = uuid.UUID("7f3b5c42-9c2a-4c8f-8b91-5e6a7c8d9e0f")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime | str | None) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        text = dt.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    else:
        parsed = dt
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def format_iso(dt: datetime | str | None) -> str | None:
    parsed = ensure_utc(dt)
    if parsed is None:
        return None
    return parsed.isoformat().replace("+00:00", "Z")


def slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "_", text.strip().lower()).strip("_")
    return cleaned or "unknown"


def canonical_team_id(league_code: str, name: str) -> str:
    return f"{league_code.lower()}_{slugify(name)}"


def deterministic_match_id(
    league_code: str,
    season: str,
    home_team_id: str,
    away_team_id: str,
    kickoff_at: datetime,
) -> str:
    date_part = ensure_utc(kickoff_at).strftime("%Y%m%d")
    key = f"{league_code}|{season}|{date_part}|{home_team_id}|{away_team_id}"
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return f"{league_code.lower()}_{date_part}_{digest}"


def deterministic_run_id(
    run_kind: str,
    league_code: str,
    model_plugin: str,
    model_version: str,
    config_hash: str,
    as_of_cutoff: datetime,
    seed: int = 0,
    use_team_news: bool = False,
    tag: str = "",
) -> str:
    parts = [
        run_kind,
        league_code,
        model_plugin,
        model_version,
        config_hash,
        format_iso(as_of_cutoff) or "",
        str(seed),
        "news1" if use_team_news else "news0",
        tag,
    ]
    return str(uuid.uuid5(NAMESPACE_PREDICTOR, "|".join(parts)))


def deterministic_forecast_id(
    run_id: str,
    match_id: str,
    market: str,
    selection: str,
    line_value: float | None,
) -> str:
    line_str = "NULL" if line_value is None else f"{float(line_value):.2f}"
    key = f"{run_id}|{match_id}|{market}|{selection}|{line_str}"
    return str(uuid.uuid5(NAMESPACE_PREDICTOR, key))


def deterministic_seed(*parts: Any) -> int:
    payload = "|".join(str(p) for p in parts).encode("utf-8")
    digest = hashlib.sha256(payload).digest()
    # Clamp to signed 63-bit range so both PostgreSQL BIGINT and SQLite INTEGER accept it
    return int.from_bytes(digest[:8], "big") & 0x7FFFFFFFFFFFFFFF

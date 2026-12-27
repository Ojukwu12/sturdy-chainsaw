"""Append-only manual team news entry and retraction helpers."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ..audit import log_audit_event
from ..db import Database
from ..ids import ensure_utc, utcnow


def add_team_news_event(
    db: Database,
    *,
    match_id: str,
    team_id: str,
    event_type: str,
    effective_at: datetime,
    entered_at: datetime | None = None,
    attack_mult: float = 1.0,
    defense_mult: float = 1.0,
    pace_mult: float = 1.0,
    payload: dict[str, Any] | None = None,
    supersedes_event_id: int | None = None,
    is_retracted: bool = False,
    actor: str = "operator",
) -> dict[str, Any]:
    """Append a team news event with both effective_at and entered_at timestamps."""
    eff = ensure_utc(effective_at)
    ent = ensure_utc(entered_at) or utcnow()
    assert eff is not None
    if not (0.5 <= attack_mult <= 1.5 and 0.5 <= defense_mult <= 1.5):
        raise ValueError("attack_mult and defense_mult must be within [0.5, 1.5]")
    if not (0.7 <= pace_mult <= 1.3):
        raise ValueError("pace_mult must be within [0.7, 1.3]")

    with db.connect() as conn:
        match = db.fetchone("SELECT league_code FROM matches WHERE match_id = ?", (match_id,), conn=conn)
        if match is None:
            raise KeyError(f"Match not found: {match_id}")
        db.execute(
            """
            INSERT INTO team_news_events (
              match_id, team_id, event_type, effective_at, entered_at,
              attack_mult, defense_mult, pace_mult, supersedes_event_id,
              is_retracted, payload_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                match_id,
                team_id,
                event_type,
                eff,
                ent,
                float(attack_mult),
                float(defense_mult),
                float(pace_mult),
                supersedes_event_id,
                is_retracted,
                json.dumps(payload or {}, sort_keys=True),
            ),
            conn=conn,
        )
        row = db.fetchone(
            "SELECT * FROM team_news_events WHERE match_id = ? AND team_id = ? ORDER BY event_id DESC LIMIT 1",
            (match_id, team_id),
            conn=conn,
        )
        log_audit_event(
            db,
            actor=actor,
            action="team_news_entry",
            league_code=match["league_code"],
            details={
                "match_id": match_id,
                "team_id": team_id,
                "event_type": event_type,
                "effective_at": eff.isoformat(),
                "entered_at": ent.isoformat(),
                "attack_mult": attack_mult,
                "defense_mult": defense_mult,
                "pace_mult": pace_mult,
                "supersedes_event_id": supersedes_event_id,
                "is_retracted": is_retracted,
            },
            conn=conn,
        )
    assert row is not None
    return row

"""Append-only audit logging, forward-only league toggles, and holdout guard."""

from __future__ import annotations

import json
from typing import Any
from uuid import uuid4

from .db import Database
from .ids import utcnow


def log_audit_event(
    db: Database,
    *,
    actor: str,
    action: str,
    details: dict[str, Any],
    league_code: str | None = None,
    old_hash: str | None = None,
    new_hash: str | None = None,
    conn: Any | None = None,
) -> None:
    payload = json.dumps(details, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    db.execute(
        """
        INSERT INTO audit_log (changed_at, actor, action, league_code, old_hash, new_hash, details_json)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (utcnow(), actor, action, league_code, old_hash, new_hash, payload),
        conn=conn,
    )


def toggle_league(
    db: Database,
    *,
    league_code: str,
    enabled: bool,
    actor: str,
    reason: str = "",
) -> dict[str, Any]:
    """Enable or disable a league forward-only without touching past rows."""
    with db.connect() as conn:
        row = db.fetchone(
            "SELECT * FROM league_registry WHERE league_code = ?",
            (league_code,),
            conn=conn,
        )
        if row is None:
            raise KeyError(f"League not found: {league_code}")
        prev_enabled = bool(row["enabled"])
        db.execute(
            "UPDATE league_registry SET enabled = ?, updated_at = ? WHERE league_code = ?",
            (enabled, utcnow(), league_code),
            conn=conn,
        )
        action = "toggle_enable" if enabled else "toggle_disable"
        log_audit_event(
            db,
            actor=actor,
            action=action,
            league_code=league_code,
            old_hash=row["config_hash"],
            new_hash=row["config_hash"],
            details={
                "previous_enabled": prev_enabled,
                "new_enabled": enabled,
                "forward_only": True,
                "reason": reason,
            },
            conn=conn,
        )
        updated = db.fetchone(
            "SELECT * FROM league_registry WHERE league_code = ?",
            (league_code,),
            conn=conn,
        )
    assert updated is not None
    updated["enabled"] = bool(updated["enabled"])
    return updated


def has_holdout_been_evaluated(db: Database, *, league_code: str, config_hash: str) -> bool:
    row = db.fetchone(
        """
        SELECT audit_id FROM audit_log
        WHERE action = 'holdout_eval' AND league_code = ? AND new_hash = ?
        LIMIT 1
        """,
        (league_code, config_hash),
    )
    return row is not None


def claim_holdout_run(
    db: Database,
    *,
    league_code: str,
    config_hash: str,
    actor: str,
) -> str:
    claim_id = uuid4().hex
    result = db.execute(
        """
        INSERT INTO holdout_run_locks (league_code, config_hash, claim_id, started_at, actor)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (league_code, config_hash) DO NOTHING
        """,
        (league_code, config_hash, claim_id, utcnow(), actor),
    )
    if result.rowcount != 1:
        raise RuntimeError(
            f"A holdout is already running for {league_code} with config_hash={config_hash}."
        )
    return claim_id


def release_holdout_run(db: Database, *, claim_id: str) -> None:
    db.execute("DELETE FROM holdout_run_locks WHERE claim_id = ?", (claim_id,))

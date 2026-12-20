"""Centralized immutable audit logging service."""

from __future__ import annotations

import json
from typing import Any

from extensions import db
from models import AuditEntry, User, utc_now


def record_audit(
    *,
    action: str,
    actor: User | None,
    entity_type: str,
    entity_id: str,
    old_state: dict[str, Any] | None,
    new_state: dict[str, Any] | None,
    result: str,
    reason: str | None = None,
    actor_override: tuple[str, str] | None = None,
) -> AuditEntry:
    """Stage an AuditEntry row in the current database transaction."""
    if actor is not None:
        username = actor.username
        role = actor.role
    elif actor_override is not None:
        username, role = actor_override
    else:
        username, role = ("anonymous", "anonymous")

    entry = AuditEntry(
        occurred_at=utc_now(),
        action=action,
        actor_username=username,
        actor_role=role,
        entity_type=entity_type,
        entity_id=str(entity_id),
        old_state=json.dumps(old_state, sort_keys=True) if old_state is not None else None,
        new_state=json.dumps(new_state, sort_keys=True) if new_state is not None else None,
        result=result,
        reason=reason[:255] if reason else None,
    )
    db.session.add(entry)
    return entry

"""The audit log: who did what to which thing, and when. Never the secret itself."""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from orbis.platform.models import AuditLog


def record(session: Session, *, actor: str, action: str, org_id: uuid.UUID | None = None,
           target_type: str | None = None, target_id: Any = None, detail: dict[str, Any] | None = None) -> AuditLog:
    entry = AuditLog(actor=actor, action=action, org_id=org_id, target_type=target_type,
                     target_id=None if target_id is None else str(target_id), detail=detail or {})
    session.add(entry)
    return entry


def user_actor(user_id: uuid.UUID) -> str:
    return f"user:{user_id}"

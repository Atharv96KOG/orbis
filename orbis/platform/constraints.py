"""
The constraints panel's backend: the limits a customer puts on Stages 5 and 6.

  GET /api/projects/{id}/constraints   what Stages 5-6 will hold a configuration to, who set each (you, or a default),
                                       and the GPUs that can be chosen
  PUT /api/projects/{id}/constraints   set some of them (null clears one back to its default)

They are TCO assumptions the customer set, so they're stored the same way (assumptions evidence) and a run pins them
like any evidence: the lock's assumptions are the starting point, and whatever the customer has set since then wins.
They are edited in Stage 5 only. Saving never re-runs anything: Registered is run again to apply them, and Simulated
inherits the ones Registered pinned (re-running Registered stales it). A result shows the constraints it was judged
against, so a changed panel next to an older result is visible, not silent.
"""
# No `from __future__ import annotations` here: FastAPI resolves the app's dependency aliases (DB, CurrentUser) in
# register_routes from live annotations.
import json
import uuid
from typing import Annotated, Any

from fastapi import Body, FastAPI, HTTPException
from sqlalchemy.orm import Session

from orbis.catalog.gpus import SPECS
from orbis.economics.assumptions import (
    NULLABLE,
    OBJECTIVES,
    Assumptions,
    AssumptionsError,
    load_assumptions,
)
from orbis.economics.constraints import KEYS, Constraints
from orbis.platform import evidence, roi
from orbis.platform.models import EvidenceKind, Project, StageRun
from orbis.platform.objectstore import ObjectStore


def pin(session: Session, project: Project, snapshot_ids: list[str]) -> list[str]:
    """`snapshot_ids` plus the project's live assumptions evidence, so the run reads the constraints as they are now."""
    have = set(snapshot_ids)
    return list(snapshot_ids) + [i for i in evidence.pin(session, project.id, [EvidenceKind.ASSUMPTIONS])
                                 if i not in have]


def _overlay(record_assumptions: dict | None, live: Assumptions | None) -> tuple[Constraints, dict[str, str]]:
    values = {k: v for k, v in Assumptions().to_dict().items() if k in KEYS}
    set_by = dict.fromkeys(KEYS, "default")
    given = record_assumptions or {}
    for k in KEYS:
        if k in given:
            values[k] = given[k]
    for k in given.get("overridden") or ():
        if k in set_by and given.get(k) is not None:
            set_by[k] = "you"
    if live is not None:
        now = live.to_dict()
        for k in live.overridden:
            if k in set_by:
                values[k] = now[k]
                # an explicit null is how a limit is cleared: that's the default again, not a setting
                set_by[k] = "default" if now[k] is None else "you"
    return Constraints.from_dict(values), set_by


def effective(session: Session, store: ObjectStore, project: Project, record_assumptions: dict | None
              ) -> tuple[Constraints, dict[str, str]]:
    """The constraints as of now: the lock's assumptions, with the customer's latest settings over them."""
    rows = [(row, store.get(row.key)) for row in evidence.live(session, project.id, [EvidenceKind.ASSUMPTIONS])]
    live = roi.latest_assumptions(session, store, rows) if rows else None
    return _overlay(record_assumptions, live)


def effective_for_run(session: Session, store: ObjectStore, run: StageRun, record_assumptions: dict | None
                      ) -> tuple[Constraints, dict[str, str]]:
    """The constraints a run was pinned to (its own assumptions evidence), not whatever the panel says today."""
    rows = evidence.pinned(session, store, run, [EvidenceKind.ASSUMPTIONS])
    live = roi.latest_assumptions(session, store, rows) if rows else None
    return _overlay(record_assumptions, live)


def apply_to_assumptions(assumptions: dict, constraints: Constraints) -> dict:
    """The lock's assumptions dict with the constraint fields replaced, for code that reads the SLOs from it."""
    out = dict(assumptions)
    out["slo_ttft_ms"], out["slo_tpot_ms"] = constraints.slo_ttft_ms, constraints.slo_tpot_ms
    return out


def merged_overrides(current: bytes | None, changes: dict[str, Any]) -> dict[str, Any]:
    """The assumptions file after `changes`: the customer's other overrides kept, a null clearing a constraint (a
    nullable one is stored as an explicit null, the others go back to their default)."""
    given = json.loads(current) if current else {}
    for k, v in changes.items():
        if v is None and k not in NULLABLE:
            given.pop(k, None)
        else:
            given[k] = v
    return given


def register_routes(app: FastAPI, *, DB, CurrentUser, own_project, store: ObjectStore, **_: Any) -> None:
    from orbis.platform import registration, stages

    def _record(session: Session, project: Project) -> dict | None:
        try:
            return registration._locked(session, store, project)[3].get("assumptions")
        except (stages.StageNotReady, ValueError):
            return None

    @app.get("/api/projects/{project_id}/constraints")
    def get_constraints(project_id: uuid.UUID, user: CurrentUser, session: DB):
        project = own_project(session, user, project_id)
        try:
            c, set_by = effective(session, store, project, _record(session, project))
        except AssumptionsError as e:
            raise HTTPException(422, f"the stored assumptions don't load: {e}") from None
        defaults, _ = _overlay(None, None)
        return {"constraints": c.to_dict(), "set_by": set_by, "defaults": defaults.to_dict(),
                "objectives": list(OBJECTIVES), "gpus": sorted(SPECS)}

    @app.put("/api/projects/{project_id}/constraints")
    def put_constraints(project_id: uuid.UUID, user: CurrentUser, session: DB, body: Annotated[dict[str, Any], Body()]):
        project = own_project(session, user, project_id)
        unknown = sorted(set(body) - set(KEYS))
        if unknown:
            raise HTTPException(422, f"not constraints: {', '.join(unknown)}")
        rows = evidence.live(session, project.id, [EvidenceKind.ASSUMPTIONS])
        newest = max(rows, key=lambda r: r.created_at, default=None)
        try:
            merged = merged_overrides(store.get(newest.key) if newest else None, body)
            load_assumptions(json.dumps(merged, sort_keys=True).encode())
        except (AssumptionsError, ValueError) as e:
            raise HTTPException(422, str(e)) from None
        roi.save_assumptions(session, store, project, user, merged)
        session.commit()
        c, set_by = effective(session, store, project, _record(session, project))
        return {"constraints": c.to_dict(), "set_by": set_by}

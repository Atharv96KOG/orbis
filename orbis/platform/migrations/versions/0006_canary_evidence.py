"""Evidence kinds canary_requests and canary_bill: what a customer measured while running the canary

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-08
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BEFORE = ("otel_traces", "service_graph", "dns_logs", "egress_logs", "terraform_json", "service_aliases",
          "cost_allocation", "gateway_logs", "usage_export", "assumptions", "contracted_rates", "eval_samples")
AFTER = BEFORE + ("canary_requests", "canary_bill")
NAME = "ck_evidence_evidence_kind"


def _check(kinds: Sequence[str]) -> str:
    return f"kind IN ({', '.join(repr(k) for k in kinds)})"


def upgrade() -> None:
    with op.batch_alter_table("evidence") as batch:
        batch.drop_constraint(op.f(NAME), type_="check")
        batch.create_check_constraint(op.f(NAME), sa.text(_check(AFTER)))


def downgrade() -> None:
    op.execute("DELETE FROM evidence WHERE kind IN ('canary_requests', 'canary_bill')")
    with op.batch_alter_table("evidence") as batch:
        batch.drop_constraint(op.f(NAME), type_="check")
        batch.create_check_constraint(op.f(NAME), sa.text(_check(BEFORE)))

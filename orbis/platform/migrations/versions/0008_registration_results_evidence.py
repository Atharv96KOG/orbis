"""Evidence kind registration_results: the customer's benchmark of the locked model on the locked GPU

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-08
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BEFORE = ("otel_traces", "service_graph", "dns_logs", "egress_logs", "terraform_json", "service_aliases",
          "cost_allocation", "gateway_logs", "usage_export", "assumptions", "contracted_rates", "eval_samples",
          "canary_requests", "canary_bill")
AFTER = BEFORE + ("registration_results",)
NAME = "ck_evidence_evidence_kind"


def _check(kinds: Sequence[str]) -> str:
    return f"kind IN ({', '.join(repr(k) for k in kinds)})"


def upgrade() -> None:
    with op.batch_alter_table("evidence") as batch:
        batch.drop_constraint(op.f(NAME), type_="check")
        batch.create_check_constraint(op.f(NAME), sa.text(_check(AFTER)))


def downgrade() -> None:
    op.execute("DELETE FROM evidence WHERE kind = 'registration_results'")
    with op.batch_alter_table("evidence") as batch:
        batch.drop_constraint(op.f(NAME), type_="check")
        batch.create_check_constraint(op.f(NAME), sa.text(_check(BEFORE)))

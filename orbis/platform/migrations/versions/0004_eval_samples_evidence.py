"""Evidence kind eval_samples: the sample prompts a customer shares for a quality check

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-05
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BEFORE = ("otel_traces", "service_graph", "dns_logs", "egress_logs", "terraform_json", "service_aliases",
          "cost_allocation", "gateway_logs", "usage_export", "assumptions", "contracted_rates")
AFTER = BEFORE + ("eval_samples",)
NAME = "ck_evidence_evidence_kind"


def _check(kinds: Sequence[str]) -> str:
    return f"kind IN ({', '.join(repr(k) for k in kinds)})"


def upgrade() -> None:
    with op.batch_alter_table("evidence") as batch:
        batch.drop_constraint(op.f(NAME), type_="check")
        batch.create_check_constraint(op.f(NAME), sa.text(_check(AFTER)))


def downgrade() -> None:
    op.execute("DELETE FROM evidence WHERE kind = 'eval_samples'")
    with op.batch_alter_table("evidence") as batch:
        batch.drop_constraint(op.f(NAME), type_="check")
        batch.create_check_constraint(op.f(NAME), sa.text(_check(BEFORE)))

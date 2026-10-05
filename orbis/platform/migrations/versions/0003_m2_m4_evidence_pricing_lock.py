"""M2-M4 tables: evidence, price_snapshot, decision_lock; stage_run.params

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-04

Plain column types, as in 0001: timestamps are timezone-aware DateTime, and
enums are VARCHAR(32) with a CHECK.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EVIDENCE_KINDS = ("otel_traces", "service_graph", "dns_logs", "egress_logs", "terraform_json", "service_aliases",
                  "cost_allocation", "gateway_logs", "usage_export", "assumptions", "contracted_rates")


def _timestamp(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    with op.batch_alter_table("stage_run") as batch:
        batch.add_column(sa.Column("params", sa.JSON(), nullable=False, server_default="{}"))

    op.create_table(
        "evidence",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("name", sa.String(300), nullable=False),
        sa.Column("key", sa.String(500), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        _timestamp("created_at"),
        _timestamp("removed_at", nullable=True),
        sa.CheckConstraint(f"kind IN ({', '.join(repr(k) for k in EVIDENCE_KINDS)})",
                           name=op.f("ck_evidence_evidence_kind")),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], name=op.f("fk_evidence_created_by_user")),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], name=op.f("fk_evidence_project_id_project")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_evidence")),
    )
    op.create_index("ix_evidence_project_kind", "evidence", ["project_id", "kind"])

    op.create_table(
        "price_snapshot",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        _timestamp("retrieved_at"),
        sa.Column("key", sa.String(500), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("records", sa.Integer(), nullable=False),
        sa.Column("parser_version", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        _timestamp("created_at"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_price_snapshot")),
    )
    op.create_index("ix_price_snapshot_source_at", "price_snapshot", ["source", "retrieved_at"])

    op.create_table(
        "decision_lock",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("stage_run_id", sa.Uuid(), nullable=False),
        sa.Column("shortlist_run_id", sa.Uuid(), nullable=False),
        sa.Column("candidate_id", sa.String(200), nullable=False),
        sa.Column("record", sa.JSON(), nullable=False),
        sa.Column("signature", sa.String(128), nullable=False),
        sa.Column("key_id", sa.String(16), nullable=False),
        sa.Column("locked_by", sa.Uuid(), nullable=True),
        _timestamp("created_at"),
        sa.ForeignKeyConstraint(["locked_by"], ["user.id"], name=op.f("fk_decision_lock_locked_by_user")),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], name=op.f("fk_decision_lock_project_id_project")),
        sa.ForeignKeyConstraint(["stage_run_id"], ["stage_run.id"], name=op.f("fk_decision_lock_stage_run_id_stage_run")),
        sa.ForeignKeyConstraint(["shortlist_run_id"], ["stage_run.id"],
                                name=op.f("fk_decision_lock_shortlist_run_id_stage_run")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_decision_lock")),
        sa.UniqueConstraint("stage_run_id", name=op.f("uq_decision_lock_stage_run_id")),
    )
    op.create_index(op.f("ix_decision_lock_project_id"), "decision_lock", ["project_id"])


def downgrade() -> None:
    for table in ("decision_lock", "price_snapshot", "evidence"):
        op.drop_table(table)
    with op.batch_alter_table("stage_run") as batch:
        batch.drop_column("params")

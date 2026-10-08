"""The drift watch: monitor, drift_check and alert

Revision ID: 0007
Revises: 0006
Create Date: 2026-10-08
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _timestamp(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "monitor",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("stage_run_id", sa.Uuid(), nullable=False),
        sa.Column("baseline_run_id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("interval_hours", sa.Float(), nullable=False),
        sa.Column("cost_alert_pct", sa.Float(), nullable=False),
        sa.Column("calibration_valid", sa.Boolean(), nullable=False),
        sa.Column("invalidated_reason", sa.Text(), nullable=True),
        _timestamp("invalidated_at", True),
        _timestamp("last_checked_at", True),
        _timestamp("next_check_at", True),
        _timestamp("created_at"),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], name=op.f("fk_monitor_project_id_project")),
        sa.ForeignKeyConstraint(["stage_run_id"], ["stage_run.id"], name=op.f("fk_monitor_stage_run_id_stage_run")),
        sa.ForeignKeyConstraint(["baseline_run_id"], ["stage_run.id"],
                                name=op.f("fk_monitor_baseline_run_id_stage_run")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_monitor")),
        sa.UniqueConstraint("project_id", name=op.f("uq_monitor_project_id")),
    )
    op.create_table(
        "drift_check",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("monitor_id", sa.Uuid(), nullable=False),
        _timestamp("checked_at"),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("material", sa.Boolean(), nullable=False),
        sa.Column("decision_changes", sa.Boolean(), nullable=False),
        sa.Column("summary", sa.JSON(), nullable=False),
        sa.Column("result_key", sa.String(500), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], name=op.f("fk_drift_check_project_id_project")),
        sa.ForeignKeyConstraint(["monitor_id"], ["monitor.id"], name=op.f("fk_drift_check_monitor_id_monitor")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_drift_check")),
    )
    op.create_index(op.f("ix_drift_check_project_id"), "drift_check", ["project_id"])
    op.create_index("ix_drift_check_monitor_at", "drift_check", ["monitor_id", "checked_at"])
    op.create_table(
        "alert",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("monitor_id", sa.Uuid(), nullable=False),
        sa.Column("drift_check_id", sa.Uuid(), nullable=True),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("severity", sa.String(16), nullable=False),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("detail", sa.JSON(), nullable=False),
        sa.Column("dedupe_key", sa.String(200), nullable=False),
        sa.Column("redecide_stage", sa.String(32), nullable=True),
        _timestamp("created_at"),
        _timestamp("acknowledged_at", True),
        sa.Column("acknowledged_by", sa.Uuid(), nullable=True),
        _timestamp("delivered_at", True),
        sa.Column("delivery_error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], name=op.f("fk_alert_project_id_project")),
        sa.ForeignKeyConstraint(["monitor_id"], ["monitor.id"], name=op.f("fk_alert_monitor_id_monitor")),
        sa.ForeignKeyConstraint(["drift_check_id"], ["drift_check.id"],
                                name=op.f("fk_alert_drift_check_id_drift_check")),
        sa.ForeignKeyConstraint(["acknowledged_by"], ["user.id"], name=op.f("fk_alert_acknowledged_by_user")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_alert")),
    )
    op.create_index(op.f("ix_alert_project_id"), "alert", ["project_id"])


def downgrade() -> None:
    for table in ("alert", "drift_check", "monitor"):
        op.drop_table(table)

"""M1 detection tables: repo_source, detection, detector_test_case

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-03

Plain column types, as in 0001: timestamps are timezone-aware DateTime, and
enums are VARCHAR(32) with a CHECK.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LAYERS = ("dependency", "call_site", "config", "engine")
STATUSES = ("proposed", "confirmed", "corrected", "rejected", "added")
ACTIONS = ("corrected", "rejected", "added")


def _check(column: str, values: Sequence[str], name: str) -> sa.CheckConstraint:
    return sa.CheckConstraint(f"{column} IN ({', '.join(repr(v) for v in values)})", name=op.f(name))


def _timestamp(name: str, nullable: bool = False) -> sa.Column:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "repo_source",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("github_installation_id", sa.BigInteger(), nullable=True),
        sa.Column("github_repository", sa.String(200), nullable=True),
        sa.Column("default_branch", sa.String(200), nullable=True),
        sa.Column("upload_key", sa.String(500), nullable=True),
        sa.Column("upload_sha256", sa.String(64), nullable=True),
        sa.Column("upload_size", sa.BigInteger(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        _check("kind", ("github", "zip"), "ck_repo_source_repo_source_kind"),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], name=op.f("fk_repo_source_created_by_user")),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], name=op.f("fk_repo_source_project_id_project")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_repo_source")),
        sa.UniqueConstraint("project_id", name=op.f("uq_repo_source_project_id")),
    )
    op.create_table(
        "detection",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("stage_run_id", sa.Uuid(), nullable=False),
        sa.Column("layer", sa.String(32), nullable=False),
        sa.Column("file", sa.String(1000), nullable=False),
        sa.Column("line", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(32), nullable=False),
        sa.Column("model", sa.String(200), nullable=True),
        sa.Column("service", sa.String(300), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("confidence", sa.Float(), nullable=False),
        sa.Column("detector_version", sa.String(100), nullable=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("correction", sa.JSON(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("reviewed_by", sa.Uuid(), nullable=True),
        _timestamp("reviewed_at", nullable=True),
        _timestamp("created_at"),
        _check("layer", LAYERS, "ck_detection_detection_layer"),
        _check("status", STATUSES, "ck_detection_detection_status"),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], name=op.f("fk_detection_project_id_project")),
        sa.ForeignKeyConstraint(["reviewed_by"], ["user.id"], name=op.f("fk_detection_reviewed_by_user")),
        sa.ForeignKeyConstraint(["stage_run_id"], ["stage_run.id"], name=op.f("fk_detection_stage_run_id_stage_run")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_detection")),
    )
    op.create_index("ix_detection_project_run", "detection", ["project_id", "stage_run_id"])

    op.create_table(
        "detector_test_case",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("project_id", sa.Uuid(), nullable=False),
        sa.Column("detection_id", sa.Uuid(), nullable=True),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("layer", sa.String(32), nullable=False),
        sa.Column("file", sa.String(1000), nullable=False),
        sa.Column("line", sa.Integer(), nullable=False),
        sa.Column("expected", sa.JSON(), nullable=True),
        sa.Column("detected", sa.JSON(), nullable=True),
        sa.Column("snapshot_key", sa.String(500), nullable=False),
        sa.Column("snapshot_sha256", sa.String(64), nullable=False),
        sa.Column("commit_sha", sa.String(64), nullable=True),
        sa.Column("detector_version", sa.String(100), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        _timestamp("created_at"),
        _check("action", ACTIONS, "ck_detector_test_case_detector_test_case_action"),
        _check("layer", LAYERS, "ck_detector_test_case_detector_test_case_layer"),
        sa.ForeignKeyConstraint(["created_by"], ["user.id"], name=op.f("fk_detector_test_case_created_by_user")),
        sa.ForeignKeyConstraint(["detection_id"], ["detection.id"],
                                name=op.f("fk_detector_test_case_detection_id_detection")),
        sa.ForeignKeyConstraint(["project_id"], ["project.id"], name=op.f("fk_detector_test_case_project_id_project")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_detector_test_case")),
    )
    op.create_index(op.f("ix_detector_test_case_project_id"), "detector_test_case", ["project_id"])


def downgrade() -> None:
    for table in ("detector_test_case", "detection", "repo_source"):
        op.drop_table(table)

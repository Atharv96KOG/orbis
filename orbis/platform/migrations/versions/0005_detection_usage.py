"""detection.usage: how each model call is used (tool calling, agents, structured output, ...)

Revision ID: 0005
Revises: 0004
Create Date: 2026-10-06
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("detection") as batch:
        batch.add_column(sa.Column("usage", sa.JSON(), nullable=False, server_default="[]"))


def downgrade() -> None:
    with op.batch_alter_table("detection") as batch:
        batch.drop_column("usage")

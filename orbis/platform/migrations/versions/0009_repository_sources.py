"""Repository sources: several per project, each a GitHub App installation or an HTTPS git URL with a token

Revision ID: 0009
Revises: 0008
Create Date: 2026-10-26

Uploaded zips are no longer a source: their rows are removed (their snapshots stay with the runs that read
them). A GitHub App source keeps its repository, now also named and given its https URL.
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KIND = "ck_repo_source_repo_source_kind"


def upgrade() -> None:
    op.execute("DELETE FROM repo_source WHERE kind = 'zip'")
    with op.batch_alter_table("repo_source") as batch:
        batch.drop_constraint(op.f("uq_repo_source_project_id"), type_="unique")
        batch.drop_constraint(op.f(KIND), type_="check")
        batch.add_column(sa.Column("name", sa.String(100), nullable=True))
        batch.add_column(sa.Column("url", sa.String(500), nullable=True))
        batch.add_column(sa.Column("credential_id", sa.Uuid(), nullable=True))
        batch.add_column(sa.Column("username", sa.String(100), nullable=True))
        batch.add_column(sa.Column("read_only", sa.String(32), nullable=True))
        batch.drop_column("upload_key")
        batch.drop_column("upload_sha256")
        batch.drop_column("upload_size")
    rows = op.get_bind().execute(sa.text("SELECT id, github_repository FROM repo_source")).all()
    for row_id, repository in rows:
        op.get_bind().execute(
            sa.text("UPDATE repo_source SET name = :name, url = :url, read_only = 'enforced' WHERE id = :id"),
            {"name": repository.rsplit("/", 1)[-1], "url": f"https://github.com/{repository}.git", "id": row_id})
    with op.batch_alter_table("repo_source") as batch:
        batch.alter_column("name", existing_type=sa.String(100), nullable=False)
        batch.alter_column("url", existing_type=sa.String(500), nullable=False)
        batch.alter_column("read_only", existing_type=sa.String(32), nullable=False)
        batch.create_check_constraint(op.f(KIND), sa.text("kind IN ('github', 'git')"))
        batch.create_unique_constraint(op.f("uq_repo_source_project_id"), ["project_id", "name"])
        batch.create_index(op.f("ix_repo_source_project_id"), ["project_id"])
        batch.create_foreign_key(op.f("fk_repo_source_credential_id_credential"), "credential",
                                 ["credential_id"], ["id"])


def downgrade() -> None:
    op.execute("DELETE FROM repo_source WHERE kind = 'git'")
    op.execute("DELETE FROM repo_source WHERE id NOT IN "
               "(SELECT MIN(id) FROM repo_source GROUP BY project_id)")  # one source per project, as before
    with op.batch_alter_table("repo_source") as batch:
        batch.drop_constraint(op.f("fk_repo_source_credential_id_credential"), type_="foreignkey")
        batch.drop_index(op.f("ix_repo_source_project_id"))
        batch.drop_constraint(op.f("uq_repo_source_project_id"), type_="unique")
        batch.drop_constraint(op.f(KIND), type_="check")
        batch.create_check_constraint(op.f(KIND), sa.text("kind IN ('github', 'zip')"))
        batch.add_column(sa.Column("upload_key", sa.String(500), nullable=True))
        batch.add_column(sa.Column("upload_sha256", sa.String(64), nullable=True))
        batch.add_column(sa.Column("upload_size", sa.BigInteger(), nullable=True))
        batch.drop_column("read_only")
        batch.drop_column("username")
        batch.drop_column("credential_id")
        batch.drop_column("url")
        batch.drop_column("name")
        batch.create_unique_constraint(op.f("uq_repo_source_project_id"), ["project_id"])

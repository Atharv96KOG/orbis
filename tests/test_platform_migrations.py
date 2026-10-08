"""The Alembic migrations build exactly the schema the models describe, and come back down cleanly."""
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from orbis.platform.db import Base, make_engine

REPO = Path(__file__).resolve().parent.parent
TABLES = {"org", "user", "project", "stage_run", "job", "job_event", "credential", "audit_log",  # M0
          "repo_source", "detection", "detector_test_case",  # M1
          "evidence", "price_snapshot", "decision_lock",  # M2-M4
          "monitor", "drift_check", "alert"}  # M7-M8


def alembic_config(url: str) -> Config:
    config = Config(str(REPO / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", url)
    config.attributes["configure_logger"] = False
    return config


def test_migrations_match_the_models_and_downgrade_cleanly(tmp_path):
    url = f"sqlite:///{tmp_path / 'migrated.db'}"
    config = alembic_config(url)
    command.upgrade(config, "head")
    engine = make_engine(url)
    with engine.connect() as connection:
        assert set(inspect(connection).get_table_names()) == TABLES | {"alembic_version"}
        diff = compare_metadata(MigrationContext.configure(connection, opts={"compare_type": True}), Base.metadata)
        assert diff == []
        indexes = {i["name"]: i for i in inspect(connection).get_indexes("stage_run")}
        assert indexes["uq_stage_run_active"]["unique"]

    command.downgrade(config, "base")
    with engine.connect() as connection:
        assert set(inspect(connection).get_table_names()) == {"alembic_version"}
    engine.dispose()

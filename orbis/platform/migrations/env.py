"""Alembic environment: the Orbis platform models, on the database ORBIS_DATABASE_URL names."""
from logging.config import fileConfig

from alembic import context

from orbis.platform import models  # noqa: F401 -- registers the tables on Base.metadata
from orbis.platform.db import Base, make_engine
from orbis.platform.settings import Settings

config = context.config
if config.config_file_name and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name)

# A caller (the tests) may pass the URL in; otherwise it's the configured database.
url = config.get_main_option("sqlalchemy.url") or Settings.from_env().database_url


def run_offline() -> None:
    context.configure(url=url, target_metadata=Base.metadata, literal_binds=True,
                      render_as_batch=url.startswith("sqlite"))
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    engine = make_engine(url)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata, compare_type=True,
                          render_as_batch=connection.dialect.name == "sqlite")
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_offline()
else:
    run_online()

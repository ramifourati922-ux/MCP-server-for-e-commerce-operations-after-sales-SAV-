"""Alembic environment. The URL comes from the app settings, never from alembic.ini."""

from alembic import context

from sav_mcp.db.models import Base
from sav_mcp.db.session import get_sync_engine, sync_url

config = context.config
target_metadata = Base.metadata


def run_offline() -> None:
    context.configure(
        url=sync_url(config.get_main_option("sqlalchemy.url") or None),
        target_metadata=target_metadata,
        literal_binds=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_online() -> None:
    engine = get_sync_engine(config.get_main_option("sqlalchemy.url") or None)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()
    engine.dispose()


if context.is_offline_mode():
    run_offline()
else:
    run_online()

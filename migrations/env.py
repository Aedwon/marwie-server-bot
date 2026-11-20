from __future__ import annotations

import asyncio
import os
from configparser import ConfigParser
from logging.config import fileConfig
from pathlib import Path
from typing import Any

from alembic import context
from alembic.config import Config
from sqlalchemy import event, pool
from sqlalchemy.engine import Connection, make_url
from sqlalchemy.ext.asyncio import async_engine_from_config

from marwie_bot.db.base import Base
from marwie_bot.db.registry import load_all_models
from marwie_bot.db.session import ensure_sqlite_parent, normalize_database_url

load_all_models()

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def _read_ini_sqlalchemy_url(alembic_config: Config) -> str | None:
    if alembic_config.config_file_name is None:
        return None
    ini_path = Path(alembic_config.config_file_name)
    if not ini_path.exists():
        return None
    parser = ConfigParser({"here": ini_path.resolve().parent.as_posix()})
    parser.read(ini_path, encoding="utf-8")
    return parser.get(alembic_config.config_ini_section, "sqlalchemy.url", fallback=None)


def _resolve_database_url(alembic_config: Config) -> str:
    explicit_url = alembic_config.attributes.get("explicit_database_url")
    if isinstance(explicit_url, str) and explicit_url.strip():
        return normalize_database_url(explicit_url)

    x_url = context.get_x_argument(as_dictionary=True).get("url")
    if isinstance(x_url, str) and x_url.strip():
        return normalize_database_url(x_url)

    configured_url = alembic_config.get_main_option("sqlalchemy.url")
    ini_url = _read_ini_sqlalchemy_url(alembic_config)
    if configured_url and configured_url.strip() and (ini_url is None or configured_url != ini_url):
        return normalize_database_url(configured_url)

    env_url = os.environ.get("DATABASE_URL")
    if env_url and env_url.strip():
        return normalize_database_url(env_url)

    if configured_url and configured_url.strip():
        return normalize_database_url(configured_url)

    raise RuntimeError("No database URL configured for Alembic migrations.")


database_url = _resolve_database_url(config)
ensure_sqlite_parent(database_url)
config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    if make_url(database_url).drivername.startswith("sqlite"):

        @event.listens_for(connectable.sync_engine, "connect")
        def _configure_sqlite_connection(
            dbapi_connection: Any,
            _connection_record: object,
        ) -> None:
            cursor = dbapi_connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
            finally:
                cursor.close()

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

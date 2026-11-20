import asyncio
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from marwie_bot.db.migrations import upgrade_database
from marwie_bot.db.session import normalize_database_url

ROOT = Path(__file__).resolve().parents[1]


def test_normalizes_plain_sqlite_url() -> None:
    assert (
        normalize_database_url("sqlite:///./data/test.db") == "sqlite+aiosqlite:///./data/test.db"
    )


def test_normalizes_postgres_url() -> None:
    assert (
        normalize_database_url("postgres://user:pass@example.com/db")
        == "postgresql+asyncpg://user:pass@example.com/db"
    )


def test_normalizes_postgresql_url() -> None:
    assert (
        normalize_database_url("postgresql://user:pass@example.com/db")
        == "postgresql+asyncpg://user:pass@example.com/db"
    )


def test_keeps_async_postgresql_url() -> None:
    value = "postgresql+asyncpg://user:pass@example.com/db"
    assert normalize_database_url(value) == value


def test_normalizes_neon_sslmode_for_asyncpg() -> None:
    normalized = normalize_database_url(
        "postgresql://user:pass@example.neon.tech/db?sslmode=require&channel_binding=require"
    )
    url = make_url(normalized)

    assert url.drivername == "postgresql+asyncpg"
    assert url.query["ssl"] == "require"
    assert "sslmode" not in url.query
    assert "channel_binding" not in url.query


def test_preserves_explicit_asyncpg_ssl_override() -> None:
    normalized = normalize_database_url(
        "postgresql+asyncpg://user:pass@example.neon.tech/db?ssl=verify-full&sslmode=require"
    )
    url = make_url(normalized)

    assert url.query["ssl"] == "verify-full"
    assert "sslmode" not in url.query


async def test_notification_emoji_storage_migration_applies_on_sqlite(tmp_path: Path) -> None:
    database_path = tmp_path / "notification-emoji-migration.sqlite3"
    await upgrade_database(f"sqlite:///{database_path}")

    with sqlite3.connect(database_path) as connection:
        columns = connection.execute("PRAGMA table_info(notification_role_buttons)").fetchall()

    emoji_column = next(column for column in columns if column[1] == "emoji")
    assert emoji_column[2] == "VARCHAR(100)"


def test_migrations_env_registers_control_plane_models() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import marwie_bot.db.registry as registry; "
                "from marwie_bot.db.base import Base; "
                "registry.load_all_models(); "
                "assert 'control_actions' in Base.metadata.tables; "
                "assert 'control_guild_snapshots' in Base.metadata.tables"
            ),
        ],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


async def test_upgrade_database_and_direct_config_ignore_ambient_database_url_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ignored_db = tmp_path / "ignored.db"
    target_db = tmp_path / "target.db"
    direct_db = tmp_path / "direct.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{ignored_db}")

    await upgrade_database(f"sqlite:///{target_db}")

    direct_config = Config(str(ROOT / "alembic.ini"))
    direct_config.set_main_option("script_location", str(ROOT / "migrations"))
    direct_config.set_main_option("sqlalchemy.url", f"sqlite+aiosqlite:///{direct_db}")
    await asyncio.to_thread(command.upgrade, direct_config, "head")

    assert target_db.exists()
    assert direct_db.exists()
    assert not ignored_db.exists()
    for db_path in (target_db, direct_db):
        with sqlite3.connect(db_path) as connection:
            version = connection.execute("SELECT version_num FROM alembic_version").fetchone()
            assert version is not None


def test_alembic_cli_honors_database_url_env_safely(tmp_path: Path) -> None:
    fallback_db = tmp_path / "fallback.db"
    cli_db = tmp_path / "cli.db"
    tmp_ini = tmp_path / "tmp_alembic.ini"

    raw_ini = (ROOT / "alembic.ini").read_text(encoding="utf-8")
    updated_ini = (
        raw_ini.replace("script_location = migrations", f"script_location = {ROOT / 'migrations'}")
        .replace("prepend_sys_path = ./src", f"prepend_sys_path = {ROOT / 'src'}")
        .replace(
            "sqlalchemy.url =",
            f"sqlalchemy.url = sqlite+aiosqlite:///{fallback_db}",
        )
    )
    tmp_ini.write_text(updated_ini, encoding="utf-8")

    env = os.environ.copy()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{cli_db}"
    alembic_bin = Path(sys.executable).with_name("alembic")
    result = subprocess.run(
        [str(alembic_bin), "-c", str(tmp_ini), "upgrade", "head"],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert cli_db.exists()
    assert not fallback_db.exists()
    with sqlite3.connect(cli_db) as connection:
        version = connection.execute("SELECT version_num FROM alembic_version").fetchone()
        assert version is not None


def test_bare_alembic_requires_database_url(tmp_path: Path) -> None:
    (tmp_path / "migrations").symlink_to(ROOT / "migrations", target_is_directory=True)
    (tmp_path / "src").symlink_to(ROOT / "src", target_is_directory=True)
    env = os.environ.copy()
    env.pop("DATABASE_URL", None)
    alembic_bin = Path(sys.executable).with_name("alembic")

    result = subprocess.run(
        [str(alembic_bin), "-c", str(ROOT / "alembic.ini"), "upgrade", "head"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "No database URL configured for Alembic migrations." in result.stderr
    assert not (tmp_path / "data" / "marwie.db").exists()

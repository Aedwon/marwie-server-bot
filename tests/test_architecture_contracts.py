from __future__ import annotations

import ast
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from discord import app_commands

from marwie_bot.bot import MarwieBot
from marwie_bot.config.settings import Settings
from marwie_bot.db.base import Base
from marwie_bot.db.migrations import upgrade_database
from marwie_bot.db.registry import load_all_models

ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = ROOT / "src" / "marwie_bot"
FEATURES_ROOT = SRC_ROOT / "features"
COMMANDS_DOC_PATH = ROOT / "docs" / "commands.md"

ALLOWED_DEFAULT_THRESHOLDS_FILES = frozenset(
    {
        "src/marwie_bot/features/configuration/schemas.py",
    }
)
LEGACY_DEFAULT_THRESHOLDS_ALLOWLIST: frozenset[str] = frozenset()
LEGACY_VIEWS_GET_COG_ALLOWLIST: frozenset[str] = frozenset()
LEGACY_CROSS_COG_SYNC_ROLES_ALLOWLIST: frozenset[str] = frozenset()
LEGACY_DEFER_COMMIT_ALLOWLIST: frozenset[str] = frozenset()


def _rel_path(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _iter_python_files(root: Path) -> list[Path]:
    return sorted(root.rglob("*.py"))


def test_all_orm_models_registered_in_db_registry() -> None:
    script = """
import importlib
import pkgutil

import marwie_bot
from marwie_bot.db import registry
from marwie_bot.db.base import Base

registry.load_all_models()
registered = set(Base.metadata.tables.keys())
assert registered, "Expected at least one ORM table in Base.metadata"

for module_info in pkgutil.walk_packages(
    marwie_bot.__path__,
    prefix=f"{marwie_bot.__name__}.",
):
    importlib.import_module(module_info.name)

discovered = set(Base.metadata.tables.keys())
unregistered = sorted(discovered - registered)
assert not unregistered, f"ORM tables missing from marwie_bot.db.registry: {unregistered}"
"""
    env = os.environ.copy()
    existing_pythonpath = env.get("PYTHONPATH")
    src_str = str(ROOT / "src")
    env["PYTHONPATH"] = (
        f"{src_str}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else src_str
    )

    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, (
        f"Subprocess failed (code={result.returncode}):\n"
        f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
    )


async def test_alembic_head_matches_orm_tables_and_columns(tmp_path: Path) -> None:
    load_all_models()
    db_path = tmp_path / "parity.db"
    await upgrade_database(f"sqlite:///{db_path}")

    orm_tables = set(Base.metadata.tables.keys())
    with sqlite3.connect(db_path) as connection:
        rows = connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
        ).fetchall()
        db_tables = {str(row[0]) for row in rows}

        assert db_tables == orm_tables, (
            f"Table mismatch between Alembic head and ORM metadata.\n"
            f"Missing in DB: {sorted(orm_tables - db_tables)}\n"
            f"Orphaned in DB: {sorted(db_tables - orm_tables)}"
        )

        for table_name in sorted(orm_tables):
            orm_columns = {col.name for col in Base.metadata.tables[table_name].columns}
            pragma_rows = connection.execute(f'PRAGMA table_info("{table_name}")').fetchall()
            db_columns = {str(row[1]) for row in pragma_rows}
            assert db_columns == orm_columns, (
                f"Column mismatch for table {table_name!r}.\n"
                f"Missing in DB: {sorted(orm_columns - db_columns)}\n"
                f"Orphaned in DB: {sorted(db_columns - orm_columns)}"
            )


def test_no_sqlalchemy_imports_in_cogs_views_or_renderers() -> None:
    target_names = {"cog.py", "views.py", "render.py"}
    target_files = [path for path in _iter_python_files(FEATURES_ROOT) if path.name in target_names]
    assert target_files, "Expected cog.py, views.py, or render.py files under features/"

    violations: list[str] = []
    for path in target_files:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "sqlalchemy" or alias.name.startswith("sqlalchemy."):
                        violations.append(f"{_rel_path(path)}:{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if module == "sqlalchemy" or module.startswith("sqlalchemy."):
                    violations.append(f"{_rel_path(path)}:{node.lineno}: from {module} import ...")

    assert not violations, "Disallowed SQLAlchemy imports in Discord layer:\n" + "\n".join(
        violations
    )


async def test_all_slash_commands_documented_in_commands_manual(tmp_path: Path) -> None:
    settings = Settings(
        database_url="sqlite+aiosqlite:///:memory:",
        message_log_cache_dir=tmp_path / "message_log_cache",
        sync_commands=False,
        enable_background_tasks=False,
        cutover_read_only=False,
    )
    bot = MarwieBot(settings)
    try:
        await bot.setup_hook()
        registered_commands = {
            f"/{cmd.qualified_name}"
            for cmd in bot.tree.walk_commands()
            if isinstance(cmd, app_commands.Command)
        }
    finally:
        await bot.close()

    assert registered_commands, "Expected slash commands to be registered on bot.tree"

    commands_md_text = COMMANDS_DOC_PATH.read_text(encoding="utf-8")
    documented_commands = set(re.findall(r"^## `(/[^`]+)`$", commands_md_text, flags=re.MULTILINE))

    missing_from_docs = sorted(registered_commands - documented_commands)
    extra_in_docs = sorted(documented_commands - registered_commands)
    if missing_from_docs or extra_in_docs:
        pytest.fail(
            "Mismatch between registered slash commands and docs/commands.md.\n"
            f"Missing from docs/commands.md: {missing_from_docs}\n"
            f"Documented but not registered: {extra_in_docs}"
        )


def test_legacy_antipattern_ratchets() -> None:
    all_src_files = _iter_python_files(SRC_ROOT)
    assert all_src_files

    default_thresholds_hits = {
        _rel_path(path)
        for path in all_src_files
        if re.search(r"\b_DEFAULT_THRESHOLDS\b", path.read_text(encoding="utf-8"))
    }
    allowed_thresholds = ALLOWED_DEFAULT_THRESHOLDS_FILES | LEGACY_DEFAULT_THRESHOLDS_ALLOWLIST
    assert default_thresholds_hits <= allowed_thresholds, (
        "Unexpected _DEFAULT_THRESHOLDS usage in: "
        f"{sorted(default_thresholds_hits - allowed_thresholds)}"
    )

    views_files = [path for path in all_src_files if path.name == "views.py"]
    assert views_files
    views_get_cog_hits = {
        _rel_path(path)
        for path in views_files
        if re.search(r"\bget_cog\(", path.read_text(encoding="utf-8"))
    }
    assert views_get_cog_hits <= LEGACY_VIEWS_GET_COG_ALLOWLIST, (
        "Unexpected get_cog( usage in views.py files: "
        f"{sorted(views_get_cog_hits - LEGACY_VIEWS_GET_COG_ALLOWLIST)}"
    )

    reputation_dir = FEATURES_ROOT / "reputation"
    cross_cog_sync_roles_hits = {
        _rel_path(path)
        for path in all_src_files
        if not path.is_relative_to(reputation_dir)
        and re.search(r"\b_sync_roles\b", path.read_text(encoding="utf-8"))
    }
    assert cross_cog_sync_roles_hits <= LEGACY_CROSS_COG_SYNC_ROLES_ALLOWLIST, (
        "Unexpected _sync_roles reference outside reputation/: "
        f"{sorted(cross_cog_sync_roles_hits - LEGACY_CROSS_COG_SYNC_ROLES_ALLOWLIST)}"
    )

    defer_commit_hits = {
        _rel_path(path)
        for path in all_src_files
        if re.search(r"\b_rob_defer_commit\b", path.read_text(encoding="utf-8"))
    }
    assert defer_commit_hits <= LEGACY_DEFER_COMMIT_ALLOWLIST, (
        "Unexpected _rob_defer_commit reference in: "
        f"{sorted(defer_commit_hits - LEGACY_DEFER_COMMIT_ALLOWLIST)}"
    )

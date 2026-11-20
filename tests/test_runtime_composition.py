from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import discord
import pytest
from discord.ext import commands

from marwie_bot.bot import EXTENSIONS, MarwieBot
from marwie_bot.config.settings import Settings
from marwie_bot.db.migrations import upgrade_database
from marwie_bot.runtime import BotRuntime, require_runtime


async def _make_ready_bot(tmp_path: Path, name: str = "runtime.db") -> MarwieBot:
    db_path = tmp_path / name
    database_url = f"sqlite+aiosqlite:///{db_path}"
    await upgrade_database(database_url)
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=database_url,
        message_log_cache_dir=tmp_path / "message_log_cache",
        sync_commands=False,
        enable_background_tasks=False,
        cutover_read_only=False,
    )
    bot = MarwieBot(settings)
    await bot.setup_hook()
    return bot


def test_require_runtime_raises_when_uninitialized() -> None:
    bot = cast(commands.Bot, SimpleNamespace(runtime=None))
    with pytest.raises(RuntimeError, match=r"BotRuntime is not initialized.*ExampleCog"):
        require_runtime(bot, "ExampleCog")

    bot_without_attr = cast(commands.Bot, SimpleNamespace())
    with pytest.raises(RuntimeError, match=r"BotRuntime is not initialized.*ExampleCog"):
        require_runtime(bot_without_attr, "ExampleCog")


@pytest.mark.asyncio
async def test_setup_hook_initializes_shared_runtime_across_all_extensions(
    tmp_path: Path,
) -> None:
    bot = await _make_ready_bot(tmp_path, "shared.db")
    try:
        runtime = bot.runtime
        assert isinstance(runtime, BotRuntime)
        assert require_runtime(bot, "TestCaller") is runtime
        assert len(bot.extensions) == len(EXTENSIONS)

        cogs_with_resources: list[str] = []
        cogs_with_features: list[str] = []
        for cog_name, cog in bot.cogs.items():
            any_cog = cast(Any, cog)
            if hasattr(any_cog, "resources"):
                cogs_with_resources.append(cog_name)
                assert any_cog.resources is runtime.resources, cog_name
            if hasattr(any_cog, "features"):
                cogs_with_features.append(cog_name)
                assert any_cog.features is runtime.features, cog_name

        assert len(cogs_with_resources) >= 15
        assert len(cogs_with_features) >= 15

        ai_cog = cast(Any, bot.get_cog("AIUpdatesCog"))
        control_cog = cast(Any, bot.get_cog("ControlPlaneCog"))
        config_cog = cast(Any, bot.get_cog("ConfigurationCog"))
        tickets_cog = cast(Any, bot.get_cog("TicketsCog"))
        reputation_cog = cast(Any, bot.get_cog("ReputationCog"))
        quizzes_cog = cast(Any, bot.get_cog("QuizzesCog"))
        analytics_cog = cast(Any, bot.get_cog("AnalyticsCog"))
        moderation_cog = cast(Any, bot.get_cog("ModerationCog"))
        trap_cog = cast(Any, bot.get_cog("CompromisedAccountTrapCog"))

        message_logs_cog = cast(Any, bot.get_cog("MessageLogsCog"))
        assert message_logs_cog is not None
        assert message_logs_cog.cache is runtime.message_log_cache

        assert ai_cog is not None
        assert control_cog is not None

        assert ai_cog.repository is runtime.ai_sources
        assert control_cog.executor.resources is runtime.resources
        assert control_cog.executor.features is runtime.features
        assert control_cog.executor.ai_sources is runtime.ai_sources
        assert control_cog.snapshots.resources is runtime.resources
        assert control_cog.snapshots.features is runtime.features
        assert control_cog.snapshots.ai_sources is runtime.ai_sources
        assert control_cog.analytics is runtime.analytics

        assert config_cog.provisioner is control_cog.executor.provisioner is runtime.provisioner
        assert tickets_cog.tickets is control_cog.executor.tickets is runtime.tickets
        assert (
            reputation_cog.service
            is quizzes_cog.reputation
            is control_cog.executor.reputation
            is runtime.reputation
        )
        assert quizzes_cog.service is control_cog.executor.quizzes is runtime.quizzes
        assert analytics_cog.analytics is control_cog.analytics is runtime.analytics
        assert moderation_cog.moderation is trap_cog.moderation is runtime.moderation
    finally:
        await bot.close()


@pytest.mark.asyncio
async def test_close_unloads_all_cogs_before_closing_database_and_clearing_runtime(
    tmp_path: Path,
) -> None:
    bot = await _make_ready_bot(tmp_path, "shutdown.db")
    events: list[tuple[str, str]] = []
    expected_cogs = list(bot.cogs.keys())
    assert expected_cogs

    for cog_name, cog in bot.cogs.items():
        original_unload = cog.cog_unload

        async def tracked_unload(
            _name: str = cog_name,
            _orig: Any = original_unload,
        ) -> None:
            events.append(("unload", _name))
            await discord.utils.maybe_coroutine(_orig)

        cast(Any, cog).cog_unload = tracked_unload

    assert bot.database is not None
    original_db_close = bot.database.close

    async def tracked_db_close() -> None:
        events.append(("db_close", "database"))
        await original_db_close()

    cast(Any, bot.database).close = tracked_db_close

    await bot.close()

    unloaded = [name for kind, name in events if kind == "unload"]
    db_close_indices = [idx for idx, (kind, _) in enumerate(events) if kind == "db_close"]

    assert set(unloaded) == set(expected_cogs)
    assert len(db_close_indices) == 1
    db_close_index = db_close_indices[0]
    assert all(idx < db_close_index for idx, (kind, _) in enumerate(events) if kind == "unload"), (
        f"Expected all cog_unload calls before database.close(), got: {events}"
    )
    assert bot.database is None
    assert bot.runtime is None

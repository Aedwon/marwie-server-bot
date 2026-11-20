from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any, cast

import pytest
from pydantic import ValidationError

import marwie_bot.features.control_plane.cog as control_cog_module
from marwie_bot.config.settings import Settings
from marwie_bot.features.control_plane.cog import ControlPlaneCog


def test_control_worker_mode_defaults_to_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CONTROL_WORKER_MODE", raising=False)

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.control_worker_mode == "webhook"


def test_control_worker_mode_accepts_always_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONTROL_WORKER_MODE", "always_on")

    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.control_worker_mode == "always_on"


def test_control_worker_mode_rejects_unknown_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CONTROL_WORKER_MODE", "poll_forever")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_always_on_starts_one_task_and_unload_cancels_it() -> None:
    cog = cast(Any, object.__new__(ControlPlaneCog))
    cog.settings = SimpleNamespace(enable_background_tasks=True, control_worker_mode="always_on")
    cog._control_task = None
    cog._next_snapshot_heartbeat = 0.0
    blocker = asyncio.Event()

    async def worker_loop() -> None:
        await blocker.wait()

    cog._control_worker_loop = worker_loop

    ControlPlaneCog._ensure_control_worker(cog)
    first = cog._control_task
    assert isinstance(first, asyncio.Task)

    ControlPlaneCog._ensure_control_worker(cog)
    assert cog._control_task is first

    await ControlPlaneCog.cog_unload(cog)
    await asyncio.sleep(0)
    assert cog._control_task is None
    assert first.cancelled()


def test_webhook_or_disabled_mode_starts_no_recurring_task() -> None:
    cog = cast(Any, object.__new__(ControlPlaneCog))
    cog._control_task = None

    cog.settings = SimpleNamespace(enable_background_tasks=True, control_worker_mode="webhook")
    ControlPlaneCog._ensure_control_worker(cog)
    assert cog._control_task is None

    cog.settings = SimpleNamespace(enable_background_tasks=False, control_worker_mode="always_on")
    ControlPlaneCog._ensure_control_worker(cog)
    assert cog._control_task is None


@pytest.mark.asyncio
async def test_control_cycle_drains_and_refreshes_due_heartbeat_without_one_guild_blocking_another(
    caplog: pytest.LogCaptureFixture,
) -> None:
    cog = cast(Any, object.__new__(ControlPlaneCog))
    cog.bot = SimpleNamespace(guilds=[SimpleNamespace(id=11), SimpleNamespace(id=22)])
    cog._next_snapshot_heartbeat = 50.0
    drained: list[str] = []
    refreshed: list[int] = []

    async def drain_actions() -> int:
        drained.append("drain")
        return 2

    async def refresh_snapshot(guild_id: int) -> None:
        refreshed.append(guild_id)
        if guild_id == 11:
            raise RuntimeError("guild refresh failed")

    cog._drain_actions = drain_actions
    cog._refresh_snapshot = refresh_snapshot

    with caplog.at_level("ERROR"):
        await ControlPlaneCog._run_control_cycle(cog, now=60.0)

    assert drained == ["drain"]
    assert refreshed == [11, 22]
    assert cog._next_snapshot_heartbeat == 120.0
    assert "Could not publish periodic control snapshot guild_id=11" in caplog.text


@pytest.mark.asyncio
async def test_worker_loop_recovers_after_unexpected_iteration_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    cog = cast(Any, object.__new__(ControlPlaneCog))
    attempts = 0
    sleeps = 0

    async def run_cycle(*, now: float) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("transient worker failure")

    async def fake_sleep(_seconds: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps >= 2:
            raise asyncio.CancelledError

    cog._run_control_cycle = run_cycle
    monkeypatch.setattr(control_cog_module.asyncio, "sleep", fake_sleep)

    with caplog.at_level("ERROR"), pytest.raises(asyncio.CancelledError):
        await ControlPlaneCog._control_worker_loop(cog)

    assert attempts == 2
    assert "Control always-on worker iteration failed" in caplog.text

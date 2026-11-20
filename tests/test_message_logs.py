import asyncio
import os
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from stat import S_IMODE
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, create_autospec

import aiohttp
import discord
import pytest
from pydantic import ValidationError

from marwie_bot.config.resources import ResourceKey
from marwie_bot.config.settings import Settings
from marwie_bot.features.message_logs import cog as message_logs_cog
from marwie_bot.features.message_logs import render
from marwie_bot.features.message_logs.cache import (
    AttachmentDownloadError,
    CachedAttachment,
    CachedMessageSnapshot,
    CacheSecurityError,
    MessageLogCache,
    download_discord_attachment,
    is_allowed_attachment_url,
    sanitize_filename,
)

NOW = datetime(2026, 11, 20, tzinfo=UTC)
URL = "https://cdn.discordapp.com/attachments/1/2/file.txt"
ATTACHMENT = CachedAttachment(7, "../../etc/passwd", "text/plain", 4, URL, "pending")


def snapshot(message_id: int = 2, *, age: int = 0) -> CachedMessageSnapshot:
    return CachedMessageSnapshot(
        1,
        3,
        message_id,
        4,
        "Author",
        False,
        NOW,
        NOW - timedelta(hours=age),
        "before",
        (ATTACHMENT,),
    )


def test_cache_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    fields = {
        "message_log_cache_max_bytes": 104_857_600,
        "message_log_max_attachment_bytes": 7_864_320,
        "message_log_cache_ttl_hours": 24,
        "message_log_cache_max_messages": 5000,
    }
    for field in (*fields, "message_log_cache_dir"):
        monkeypatch.delenv(field.upper(), raising=False)
    settings = Settings()
    assert settings.message_log_cache_dir == Path("data/message_log_cache")
    assert Settings(message_log_cache_dir=tmp_path).message_log_cache_dir == tmp_path
    monkeypatch.setenv("MESSAGE_LOG_CACHE_DIR", str(tmp_path))
    assert Settings().message_log_cache_dir == tmp_path
    for field, expected in fields.items():
        assert getattr(settings, field) == expected
        for invalid in (0, -1):
            monkeypatch.setenv(field.upper(), str(invalid))
            with pytest.raises(ValidationError, match=field):
                Settings()
        monkeypatch.delenv(field.upper())
    assert not (tmp_path / "data").exists()


def test_cache_sanitize_filename() -> None:
    assert sanitize_filename("../../etc/passwd") == "etcpasswd"
    assert sanitize_filename("..\\\x00\n") == "attachment"
    filename = sanitize_filename("a" * 300 + ".txt")
    assert len(filename) <= 180
    assert filename.endswith(".txt")


async def test_cache_persistence_and_permissions(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    cache = MessageLogCache(root, clock=lambda: NOW)
    assert not root.exists()
    assert await cache.get_snapshot(1, 2) is None
    assert not root.exists()
    assert await cache.store_snapshot(snapshot())
    assert await cache.store_attachment_bytes(1, 2, 7, b"data")
    message = root / "1" / "2"
    assert {path.name for path in message.iterdir()} == {"meta.json", "7.bin"}
    for path in (root, root / "1", message):
        assert S_IMODE(path.stat().st_mode) == 0o700
    for path in message.iterdir():
        assert S_IMODE(path.stat().st_mode) == 0o600

    restarted = MessageLogCache(root, clock=lambda: NOW)
    stored = replace(ATTACHMENT, filename="etcpasswd", status="stored", stored_bytes=4)
    assert await restarted.get_snapshot(1, 2) == replace(snapshot(), attachments=(stored,))
    assert await restarted.read_attachment_bytes(1, 2, 7) == b"data"
    assert await restarted.read_message_blobs(1, 2) == {7: b"data"}
    previous, removed = await restarted.update_edit(1, 2, content="after", attachments=[])
    assert previous == replace(snapshot(), attachments=(stored,))
    assert removed == {7: b"data"}
    assert not (message / "7.bin").exists()

    restarted = MessageLogCache(root, clock=lambda: NOW)
    assert await restarted.pop_message(1, 2) == (
        replace(snapshot(), content="after", attachments=()),
        {},
    )
    assert not (root / "1").exists()
    assert await MessageLogCache(root, clock=lambda: NOW).get_snapshot(1, 2) is None


@pytest.mark.parametrize("component", [".", "1", "1/2", "1/2/meta.json", "1/2/7.bin"])
async def test_cache_rejects_symlinks(tmp_path: Path, component: str) -> None:
    root = tmp_path / "cache"
    cache = MessageLogCache(root, clock=lambda: NOW)
    assert await cache.store_snapshot(snapshot())
    assert await cache.store_attachment_bytes(1, 2, 7, b"data")
    path = root / component
    outside = tmp_path / "outside"
    path.rename(outside)
    path.symlink_to(outside, target_is_directory=outside.is_dir())
    with pytest.raises(CacheSecurityError):
        await MessageLogCache(root, clock=lambda: NOW).startup_sweep()
    with pytest.raises(CacheSecurityError):
        await cache.read_attachment_bytes(1, 2, 7)
    with pytest.raises(CacheSecurityError):
        await cache.store_attachment_bytes(1, 2, 7, b"new")
    assert path.is_symlink()


async def test_cache_rejects_invalid_ids(tmp_path: Path) -> None:
    cache = MessageLogCache(tmp_path / "cache", clock=lambda: NOW)
    with pytest.raises(CacheSecurityError):
        await cache.get_snapshot(True, 2)
    with pytest.raises(CacheSecurityError):
        await cache.store_snapshot(snapshot(-1))
    with pytest.raises(CacheSecurityError):
        await cache.store_snapshot(
            replace(snapshot(), attachments=(replace(ATTACHMENT, attachment_id=0),))
        )


@pytest.mark.parametrize("cause", ["pop", "eviction", "edit", "expiry"])
async def test_cache_rejects_late_blob_writes(tmp_path: Path, cause: str) -> None:
    now = NOW
    root = tmp_path / "cache"
    cache = MessageLogCache(root, max_messages=1, clock=lambda: now)
    assert await cache.store_snapshot(snapshot())
    if cause == "pop":
        assert await cache.pop_message(1, 2) == (
            replace(snapshot(), attachments=(replace(ATTACHMENT, filename="etcpasswd"),)),
            {},
        )
    elif cause == "eviction":
        assert await cache.store_snapshot(snapshot(3))
    elif cause == "edit":
        await cache.update_edit(1, 2, content="after", attachments=[])
    else:
        now += timedelta(hours=24)
    assert not await cache.store_attachment_bytes(1, 2, 7, b"late")
    message = root / "1" / "2"
    assert message.exists() == (cause == "edit")
    assert not (message / "7.bin").exists()


async def test_cache_startup_sweep(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    cache = MessageLogCache(root, clock=lambda: NOW)
    assert await cache.store_snapshot(snapshot())
    assert await cache.store_snapshot(snapshot(3, age=23))
    assert await cache.store_attachment_bytes(1, 2, 7, b"data")
    for relative in ("1/2/interrupted.tmp", "1/2/99.bin", "1/4/meta.json"):
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"invalid")
    (root / "9").mkdir()
    restarted = MessageLogCache(root, clock=lambda: NOW + timedelta(hours=1))
    await restarted.startup_sweep()
    assert restarted.message_count == 1
    assert await restarted.read_attachment_bytes(1, 2, 7) == b"data"
    assert {path.name for path in (root / "1" / "2").iterdir()} == {"meta.json", "7.bin"}
    assert {path.name for path in (root / "1").iterdir()} == {"2"}
    assert not (root / "9").exists()
    assert await restarted.prune(NOW + timedelta(hours=24)) == 1
    assert not (root / "1").exists()


async def test_cache_sweep_removes_unreadable_message_directory(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    unreadable = root / "1" / "2"
    unreadable.mkdir(parents=True)
    unreadable.chmod(0o000)
    try:
        readonly = MessageLogCache(root, read_only=True, clock=lambda: NOW)
        assert await readonly.startup_sweep() == 0
        assert S_IMODE(unreadable.stat().st_mode) == 0o000
        assert await MessageLogCache(root, clock=lambda: NOW).startup_sweep() == 1
        assert not (root / "1").exists()
    finally:
        if unreadable.exists():
            unreadable.chmod(0o700)


async def test_cache_enforces_byte_limits_and_reservations(tmp_path: Path) -> None:
    cache = MessageLogCache(
        tmp_path, max_total_bytes=2200, max_attachment_bytes=1000, clock=lambda: NOW
    )
    assert await cache.store_snapshot(snapshot(2, age=1))
    assert await cache.store_snapshot(snapshot(3))
    assert not await cache.store_attachment_bytes(1, 2, 7, bytes(1001))
    assert await cache.store_attachment_bytes(1, 2, 7, bytes(900))
    async with cache.reserve_bytes(1000):
        assert cache.reserved_bytes == 1000
        assert cache.total_bytes + cache.reserved_bytes <= 2200
        assert await cache.get_snapshot(1, 2) is None
        assert await cache.get_snapshot(1, 3) is not None
    assert cache.reserved_bytes == 0
    assert await cache.store_snapshot(snapshot(4))
    assert await cache.store_attachment_bytes(1, 3, 7, bytes(1000))
    assert await cache.store_attachment_bytes(1, 4, 7, bytes(1000))
    assert await cache.get_snapshot(1, 3) is None
    assert await cache.read_attachment_bytes(1, 4, 7) == bytes(1000)
    message_dir = tmp_path / "1" / "4"
    assert cache.total_bytes == (message_dir / "meta.json").stat().st_size + 1000


async def test_cache_old_snapshot_does_not_displace_newer_entries(tmp_path: Path) -> None:
    cache = MessageLogCache(tmp_path, max_messages=1, clock=lambda: NOW)
    assert await cache.store_snapshot(snapshot(3))
    assert not await cache.store_snapshot(snapshot(2, age=1))
    assert await cache.get_snapshot(1, 3) is not None
    assert not (tmp_path / "1" / "2").exists()


async def test_cache_read_only_never_mutates(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    writable = MessageLogCache(root, clock=lambda: NOW)
    assert await writable.store_snapshot(snapshot())
    assert await writable.store_attachment_bytes(1, 2, 7, b"data")
    (root / "1" / "2" / "orphan.tmp").touch()
    before = {
        path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }
    readonly = MessageLogCache(root, read_only=True, clock=lambda: NOW)
    missing = tmp_path / "missing"
    for cache in (readonly, MessageLogCache(missing, read_only=True, clock=lambda: NOW)):
        assert await cache.startup_sweep() == 0
        previous = await cache.get_snapshot(1, 2)
        assert not await cache.store_snapshot(snapshot(3))
        assert not await cache.store_attachment_bytes(1, 2, 7, b"new")
        async with cache.reserve_bytes(1000):
            assert cache.reserved_bytes == 0
        blobs = {7: b"data"} if previous else {}
        assert await cache.update_edit(1, 2, content="after", attachments=[]) == (previous, blobs)
        assert await cache.pop_message(1, 2) == ((previous, blobs) if previous else None)
        assert await cache.prune(NOW + timedelta(hours=48)) == 0
        assert await cache.get_snapshot(1, 2) == previous
    after = {
        path: (path.stat().st_mtime_ns, path.read_bytes() if path.is_file() else None)
        for path in root.rglob("*")
    }
    assert after == before
    assert not missing.exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a",
        "http://cdn.discordapp.com/a",
        "https://user:pass@cdn.discordapp.com/a",
        "https://cdn.discordapp.com:444/a",
        "https://cdn.discordapp.com:bad/a",
        "https://cdn.discordapp.com.example.org/a",
    ],
)
async def test_cache_downloader_rejects_url_before_network(url: str) -> None:
    session = create_autospec(aiohttp.ClientSession, instance=True)
    assert not is_allowed_attachment_url(url)
    with pytest.raises(AttachmentDownloadError):
        await download_discord_attachment(url, max_bytes=8, session=session)
    session.get.assert_not_called()


@pytest.mark.parametrize(
    ("status", "length", "expected_chunks"),
    [(302, "4", 0), (200, "9", 0), (200, "4", 2), (200, None, 2), (200, "bad", 2)],
)
async def test_cache_downloader_aborts_oversize_or_bad_status(
    status: int,
    length: str | None,
    expected_chunks: int,
) -> None:
    requested_chunks = 0

    async def chunks(size: int) -> AsyncIterator[bytes]:
        nonlocal requested_chunks
        assert size == 65536
        for piece in (b"1234", b"56789", b"unread"):
            requested_chunks += 1
            yield piece

    session = create_autospec(aiohttp.ClientSession, instance=True)
    response = MagicMock(spec=aiohttp.ClientResponse)
    response.status = status
    response.headers = {} if length is None else {"Content-Length": length}
    response.content.iter_chunked = chunks
    session.get.return_value.__aenter__.return_value = response

    with pytest.raises(AttachmentDownloadError):
        await download_discord_attachment(URL, max_bytes=8, session=session, timeout_seconds=2)
    session.get.assert_called_once_with(
        URL, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=2)
    )
    assert requested_chunks == expected_chunks


async def test_cache_downloader_success_and_timeout() -> None:
    async def chunks(size: int) -> AsyncIterator[bytes]:
        yield b"1234"

    url = "https://MEDIA.DISCORDAPP.NET:443/a"
    assert is_allowed_attachment_url(url)
    session = create_autospec(aiohttp.ClientSession, instance=True)
    response = MagicMock(spec=aiohttp.ClientResponse)
    response.status = 200
    response.headers = {}
    response.content.iter_chunked = chunks
    session.get.return_value.__aenter__.return_value = response
    assert await download_discord_attachment(url, max_bytes=4, session=session) == b"1234"

    session.get.return_value.__aenter__.side_effect = TimeoutError
    with pytest.raises(AttachmentDownloadError, match="timeout"):
        await download_discord_attachment(url, max_bytes=4, session=session)


def test_render_message_edit_details() -> None:
    jump_url = "https://discord.com/channels/1/3/2"
    embed = render.render_message_edit_embed(
        channel_id=3,
        message_id=2,
        author_id=4,
        jump_url=jump_url,
        before="before",
        after="after",
        removed=(
            render.AttachmentStatusLine(replace(ATTACHMENT, filename="old.txt"), "re_uploaded"),
        ),
        added=("new.txt",),
        remaining=("kept.txt",),
    )
    assert embed.title == "Message edited"
    assert embed.color == discord.Color.gold()
    assert embed.description == f"[Jump to message]({jump_url})"
    fields = {field.name: field.value or "" for field in embed.fields}
    assert fields["Channel"] == "<#3>"
    assert fields["Author"] == "<@4> (ID: 4)"
    assert fields["Message ID"] == "2"
    assert fields["Before"] == "before"
    assert fields["After"] == "after"
    assert "Removed: old.txt (re-uploaded)" in fields["Attachments"]
    assert "Added: new.txt" in fields["Attachments"]
    assert "Remaining: kept.txt" in fields["Attachments"]


@pytest.mark.parametrize(
    ("before", "expected"),
    [("", "*(empty)*"), (None, "*(previous content not cached)*")],
)
def test_render_message_edit_empty_and_unknown(before: str | None, expected: str) -> None:
    embed = render.render_message_edit_embed(
        channel_id=None,
        message_id=2,
        jump_url="https://discord.com/channels/1/3/2",
        before=before,
        after="",
    )
    fields = {field.name: field.value or "" for field in embed.fields}
    assert fields["Channel"] == "Unknown channel"
    assert fields["Author"] == "Unknown (not cached)"
    assert fields["Before"] == expected
    assert fields["After"] == "*(empty)*"
    assert "Attachments" not in fields


def _assert_embed_limits(embed: discord.Embed) -> None:
    assert len(embed.title or "") <= 256
    assert len(embed.description or "") <= 4096
    assert len(embed.footer.text or "") <= 2048
    assert len(embed.fields) <= 25
    assert len(embed) <= 6000
    for field in embed.fields:
        assert 1 <= len(field.name or "") <= 256
        assert 1 <= len(field.value or "") <= 1024


def test_render_message_edit_limits() -> None:
    embed = render.render_message_edit_embed(
        channel_id=3,
        message_id=2,
        jump_url="https://discord.com/channels/1/3/2",
        before="b" * 3200,
        after="a" * 3300,
        added=tuple(f"{index}-{'n' * 170}.txt" for index in range(40)),
        note="Upload failed. " + "n" * 3000,
    )
    _assert_embed_limits(embed)
    fields = {field.name: field.value or "" for field in embed.fields}
    assert fields["Before"].endswith("...")
    assert fields["After"].endswith("...")
    assert "more attachments" in fields["Attachments"]
    assert (embed.footer.text or "").startswith("Upload failed.")


def test_render_message_delete_details() -> None:
    embed = render.render_message_delete_embed(
        channel_id=3,
        message_id=2,
        author_id=4,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        content="",
        was_cached=True,
        attachments=(
            render.AttachmentStatusLine(replace(ATTACHMENT, filename="ok"), "re_uploaded"),
            render.AttachmentStatusLine(replace(ATTACHMENT, filename="big"), "too_large"),
            render.AttachmentStatusLine(replace(ATTACHMENT, filename="url"), "disallowed_url"),
            render.AttachmentStatusLine(replace(ATTACHMENT, filename="miss"), "unavailable"),
            render.AttachmentStatusLine(replace(ATTACHMENT, filename="fail"), "upload_failed"),
            render.AttachmentStatusLine(replace(ATTACHMENT, filename="cap"), "batch_cap"),
        ),
        note="One attachment upload failed.",
    )
    assert embed.title == "Message deleted"
    assert embed.color == discord.Color.red()
    fields = {field.name: field.value or "" for field in embed.fields}
    assert fields["Channel"] == "<#3>"
    assert fields["Author"] == "<@4> (ID: 4)"
    assert fields["Message ID"] == "2"
    assert fields["Content"] == "*(empty)*"
    assert fields["Original Sent"] == "<t:1767225600:f>"
    assert fields["Attachments"].splitlines() == [
        "ok (re-uploaded)",
        "big (skipped > 7.5 MiB)",
        "url (skipped: disallowed URL)",
        "miss (unavailable / not cached)",
        "fail (upload failed)",
        "cap (omitted due to batch cap)",
    ]
    assert embed.footer.text == "One attachment upload failed."


def test_render_message_delete_uncached() -> None:
    embed = render.render_message_delete_embed(channel_id=None, message_id=2, was_cached=False)
    fields = {field.name: field.value or "" for field in embed.fields}
    assert fields["Author"] == "Unknown (not cached)"
    assert fields["Content"] == "*(message was not cached before deletion)*"
    assert "Original Sent" not in fields


def test_render_message_delete_limits() -> None:
    embed = render.render_message_delete_embed(
        channel_id=3,
        message_id=2,
        was_cached=True,
        content="c" * 4000,
        attachments=(
            render.AttachmentStatusLine(replace(ATTACHMENT, filename="f" * 4000), "upload_failed"),
        )
        * 30,
        note="n" * 6000,
    )
    _assert_embed_limits(embed)
    fields = {field.name: field.value or "" for field in embed.fields}
    assert "upload failed" in fields["Attachments"]
    assert "25 more attachments" in fields["Attachments"]


def test_render_bulk_delete_counts() -> None:
    embed = render.render_bulk_delete_embed(
        channel_id=3,
        deleted_count=4,
        recovered_count=2,
        recovered_attachment_count=1,
        omitted_count=3,
        note="Transcript upload failed. " + "n" * 6000,
    )
    assert embed.title == "Bulk message delete"
    assert embed.color == discord.Color.dark_red()
    fields = {field.name: field.value or "" for field in embed.fields}
    assert fields["Channel"] == "<#3>"
    assert fields["Deleted"] == "4"
    assert fields["Recovered"] == "2 / 4"
    assert "Recovered attachments: 1" in fields["Attachments"]
    assert "3 omitted" in fields["Attachments"]
    assert "unavailable" in fields["Attachments"]
    assert (embed.footer.text or "").startswith("Transcript upload failed.")
    _assert_embed_limits(embed)


def test_render_bulk_delete_transcript_orders_mixed_timestamps() -> None:
    first = datetime(2026, 1, 1, 8, tzinfo=timezone(timedelta(hours=8)))
    middle = discord.utils.time_snowflake(datetime(2026, 1, 1, 0, 1, tzinfo=UTC))
    later = datetime(2026, 1, 1, 0, 2, tzinfo=UTC).replace(tzinfo=None)
    transcript = render.format_bulk_delete_transcript(
        guild_id=1,
        channel_id=3,
        entries=(
            render.BulkDeleteEntry(4, "Zoë", later, "naïve", ("café.txt",)),
            render.BulkDeleteEntry(middle, "Unknown", None, "", was_cached=False),
            render.BulkDeleteEntry(3, "First", first, ""),
            render.BulkDeleteEntry(2, "Earlier ID", first, "Tie"),
        ),
    ).decode("utf-8")
    assert transcript.startswith("Guild: 1\nChannel: 3\nDeleted: 4\nRecovered: 3\n")
    assert transcript.index("Message ID: 2") < transcript.index("Message ID: 3")
    assert transcript.index("Message ID: 3") < transcript.index(f"Message ID: {middle}")
    assert transcript.index(f"Message ID: {middle}") < transcript.index("Message ID: 4")
    assert transcript.count("2026-01-01T00:00:00Z") == 2
    assert "2026-01-01T00:02:00Z" in transcript
    assert "unknown-time" in transcript
    assert "*(empty)*" in transcript
    assert "*(message was not cached before deletion)*" in transcript
    assert all(text in transcript for text in ("Zoë", "naïve", "café.txt"))


def test_render_batch_upload_limits_include_transcript() -> None:
    transcript = render.UploadFileSpec("transcript.txt", b"t")
    exact_fit = render.UploadFileSpec("exact.bin", b"x" * 7_864_319)
    oversized = render.UploadFileSpec("oversized.bin", b"x" * 7_864_321)
    small = [render.UploadFileSpec(f"{index}.txt", b"x") for index in range(11)]
    batches = render.batch_upload_files([transcript, oversized, exact_fit, *small])
    assert batches == [[transcript, exact_fit], small[:10], small[10:]]
    assert all(1 <= len(batch) <= 10 for batch in batches)
    assert all(sum(len(file.data) for file in batch) <= 7_864_320 for batch in batches)


@pytest.mark.parametrize(("max_files", "max_bytes"), [(0, 1), (1, 0), (-1, 1), (1, -1)])
def test_render_batch_upload_rejects_invalid_limits(max_files: int, max_bytes: int) -> None:
    with pytest.raises(ValueError, match="Upload batch limits must be at least 1"):
        render.batch_upload_files([], max_files_per_batch=max_files, max_batch_bytes=max_bytes)


@pytest.fixture
def cog_context(tmp_path: Path) -> Any:
    source = SimpleNamespace(
        id=3, category_id=None, permissions_for=lambda role: SimpleNamespace(view_channel=True)
    )
    destination = MagicMock(spec=discord.TextChannel)
    destination.permissions_for.return_value = discord.Permissions.none()
    destination.send = AsyncMock()
    guild = SimpleNamespace(
        id=1,
        default_role=object(),
        get_channel_or_thread=MagicMock(return_value=source),
        get_channel=MagicMock(return_value=destination),
    )
    bot = SimpleNamespace(get_guild=lambda guild_id: guild, settings=None)
    resources = SimpleNamespace(
        list_for_guild=AsyncMock(
            return_value=[SimpleNamespace(key=ResourceKey.MESSAGE_LOG, discord_id=99)]
        )
    )
    config = SimpleNamespace(enabled=True, config={})
    features = SimpleNamespace(get=AsyncMock(return_value=config))
    settings = Settings(message_log_cache_dir=tmp_path / "cache", enable_background_tasks=False)
    cache = MessageLogCache(settings.message_log_cache_dir, clock=lambda: NOW)
    attachment = SimpleNamespace(
        id=7, filename="file.txt", url=URL, size=4, content_type="text/plain"
    )
    message = SimpleNamespace(
        guild=guild,
        channel=source,
        id=2,
        author=SimpleNamespace(id=4, bot=False),
        webhook_id=None,
        content="before",
        created_at=NOW,
        attachments=[attachment],
    )
    payload = SimpleNamespace(guild_id=1, channel_id=3, message_id=2, data={}, cached_message=None)
    return SimpleNamespace(
        bot=bot,
        settings=settings,
        cache=cache,
        root=settings.message_log_cache_dir,
        guild=guild,
        source=source,
        destination=destination,
        resources=resources,
        features=features,
        config=config,
        message=message,
        payload=payload,
    )


def _init_cog(ctx: Any) -> None:
    ctx.cog = message_logs_cog.MessageLogsCog(
        ctx.bot, ctx.resources, ctx.features, ctx.cache, settings=ctx.settings, clock=lambda: NOW
    )


SENSITIVE_TEST_KEYS = [
    ResourceKey.MESSAGE_LOG,
    ResourceKey.MODERATION_LOG,
    ResourceKey.BOT_LOG,
    ResourceKey.TICKET_LOGS,
    ResourceKey.TICKET_PANEL,
    ResourceKey.ANON_QUESTIONS,
    ResourceKey.ANON_MESSAGES_PANEL,
    ResourceKey.ANON_MESSAGES_SUBMISSIONS,
    ResourceKey.ANON_MESSAGES_AUDIT_LOG,
    ResourceKey.COMPROMISED_ACCOUNT_TRAP,
]


@pytest.mark.parametrize(
    "reason",
    [
        "dm",
        "unresolved",
        "private",
        "private_thread",
        "missing_parent",
        "private_parent",
        "ticket",
        "ignored",
        "ignored_parent",
        "public_destination",
        "disabled",
        *[(key, scope) for key in SENSITIVE_TEST_KEYS for scope in ("source", "parent")],
    ],
)
async def test_cog_privacy(cog_context: Any, reason: Any, caplog: pytest.LogCaptureFixture) -> None:
    ctx = cog_context
    _init_cog(ctx)
    parent = SimpleNamespace(
        id=8, category_id=None, permissions_for=lambda role: discord.Permissions(view_channel=True)
    )
    if reason in ("private_thread", "ignored_parent", "missing_parent", "private_parent") or (
        isinstance(reason, tuple) and reason[1] == "parent"
    ):
        ctx.source.parent_id = 8
        ctx.source.parent = parent
        ctx.source.is_private = lambda: reason == "private_thread"
    if reason == "dm":
        ctx.message.guild = ctx.payload.guild_id = None
    elif reason == "unresolved":
        ctx.guild.get_channel_or_thread.return_value = None
    elif reason == "private":
        ctx.source.permissions_for = lambda role: discord.Permissions.none()
    elif reason == "missing_parent":
        ctx.source.parent = None
        ctx.guild.get_channel.side_effect = lambda channel_id: (
            ctx.destination if channel_id == 99 else None
        )
    elif reason == "private_parent":
        parent.permissions_for = lambda role: discord.Permissions.none()
    elif reason == "disabled":
        ctx.config.enabled = False
    elif reason == "ticket":
        ctx.source.category_id = 8
        ctx.resources.list_for_guild.return_value.append(
            SimpleNamespace(key=ResourceKey.TICKET_CATEGORY, discord_id=8)
        )
    elif reason in ("ignored", "ignored_parent"):
        ctx.config.config["ignored_channel_ids"] = [3 if reason == "ignored" else 8]
    elif reason == "public_destination":
        ctx.destination.permissions_for.return_value = discord.Permissions(view_channel=True)
    elif isinstance(reason, tuple):
        key, scope = reason
        ctx.resources.list_for_guild.return_value.append(
            SimpleNamespace(key=key, discord_id=3 if scope == "source" else 8)
        )

    await ctx.cog.on_message(ctx.message)
    ctx.payload.data = {"author": {"id": "4"}, "content": "edit"}
    await ctx.cog.on_raw_message_edit(ctx.payload)
    await ctx.cog.on_raw_message_delete(ctx.payload)
    assert not ctx.root.exists()
    ctx.destination.send.assert_not_called()
    if reason == "public_destination":
        assert sum("public" in record.message for record in caplog.records) == 1


def _sent_fields(ctx: Any) -> dict[str, str]:
    embed = ctx.destination.send.call_args.kwargs["embed"]
    return {field.name: field.value for field in embed.fields}


def _assert_safe_mentions(ctx: Any) -> None:
    for call in ctx.destination.send.call_args_list:
        mentions = call.kwargs["allowed_mentions"]
        assert (mentions.everyone, mentions.users, mentions.roles, mentions.replied_user) == (
            False,
            False,
            False,
            False,
        )


async def test_cog_partial_edit_and_removed_blob(cog_context: Any) -> None:
    ctx = cog_context
    _init_cog(ctx)
    assert await ctx.cache.store_snapshot(snapshot())
    assert await ctx.cache.store_attachment_bytes(1, 2, 7, b"data")
    ctx.payload.data = {"embeds": [{}]}
    await ctx.cog.on_raw_message_edit(ctx.payload)
    ctx.destination.send.assert_not_called()
    ctx.payload.data = {
        "content": "before",
        "attachments": [{"id": "7", "filename": "file.txt", "size": 4, "url": URL}],
    }
    await ctx.cog.on_raw_message_edit(ctx.payload)
    ctx.destination.send.assert_not_called()
    ctx.payload.data = {"content": ""}
    await ctx.cog.on_raw_message_edit(ctx.payload)
    assert _sent_fields(ctx)["Before"] == "before"
    assert _sent_fields(ctx)["After"] == "*(empty)*"
    assert await ctx.cache.read_attachment_bytes(1, 2, 7) == b"data"
    ctx.payload.data = {"content": "edit 2"}
    await ctx.cog.on_raw_message_edit(ctx.payload)
    assert _sent_fields(ctx)["Before"] == "*(empty)*"
    ctx.payload.data = {"attachments": []}
    await ctx.cog.on_raw_message_edit(ctx.payload)
    fields = _sent_fields(ctx)
    assert fields["Before"] == fields["After"] == "edit 2"
    assert "re-uploaded" in fields["Attachments"]
    assert await ctx.cache.read_attachment_bytes(1, 2, 7) is None
    assert ctx.destination.send.call_args.kwargs["files"]
    _assert_safe_mentions(ctx)


async def test_cog_prefers_discord_cached_edit_metadata(cog_context: Any) -> None:
    ctx = cog_context
    _init_cog(ctx)
    assert await ctx.cache.store_snapshot(snapshot())
    ctx.message.content = "newer"
    ctx.message.author.id = 5
    ctx.payload.cached_message = ctx.message
    ctx.payload.data = {"content": "after"}
    await ctx.cog.on_raw_message_edit(ctx.payload)
    assert _sent_fields(ctx)["Before"] == "newer"
    assert "<@5>" in _sent_fields(ctx)["Author"]
    updated = await ctx.cache.get_snapshot(1, 2)
    assert updated.author_id == 5
    assert updated.content == "after"


@pytest.mark.parametrize("data", [{}, {"author": {"id": "4", "bot": True}}, {"webhook_id": "8"}])
async def test_cog_skips_nonhuman_or_unverified_edits(cog_context: Any, data: Any) -> None:
    ctx = cog_context
    _init_cog(ctx)
    ctx.payload.data = {"content": "after", **data}
    await ctx.cog.on_raw_message_edit(ctx.payload)
    ctx.destination.send.assert_not_called()
    assert not ctx.root.exists()


async def test_cog_delete_waits_for_download(
    cog_context: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = cog_context
    _init_cog(ctx)
    started = asyncio.Event()
    release = asyncio.Event()

    async def download(url: str, **kwargs: Any) -> bytes:
        started.set()
        await release.wait()
        return b"data"

    async def send(**kwargs: Any) -> None:
        assert await ctx.cache.get_snapshot(1, 2) is None
        assert kwargs["files"][0].fp.read() == b"data"

    monkeypatch.setattr(message_logs_cog, "download_discord_attachment", download)
    ctx.destination.send.side_effect = send
    try:
        await ctx.cog.on_message(ctx.message)
        await asyncio.wait_for(started.wait(), 1)
        deletion = asyncio.create_task(ctx.cog.on_raw_message_delete(ctx.payload))
        await asyncio.sleep(0)
        assert not deletion.done()
        release.set()
        await asyncio.wait_for(deletion, 2)
        assert _sent_fields(ctx)["Content"] == "before"
        assert not await ctx.cache.store_attachment_bytes(1, 2, 7, b"late")
        assert not (ctx.root / "1" / "2").exists()
        _assert_safe_mentions(ctx)
    finally:
        await ctx.cog.cog_unload()


@pytest.mark.parametrize("unrecoverable", [False, True])
async def test_cog_upload_413(cog_context: Any, unrecoverable: bool) -> None:
    ctx = cog_context
    _init_cog(ctx)

    async def send(**kwargs: Any) -> None:
        if len(kwargs.get("files", [])) > 1 or (unrecoverable and kwargs.get("files")):
            raise discord.HTTPException(SimpleNamespace(status=413, reason="Too large"), "limit")

    ctx.destination.send.side_effect = send
    files = [render.UploadFileSpec(name, b"data") for name in ("a.txt", "b.txt")]
    await ctx.cog._send_log_with_files(ctx.destination, discord.Embed(title="Log"), files)
    calls = [call.kwargs for call in ctx.destination.send.call_args_list]
    assert [len(call.get("files", [])) for call in calls[:3]] == [2, 1, 0 if unrecoverable else 1]
    if unrecoverable:
        assert "could not be uploaded" in calls[2]["embed"].footer.text
    else:
        assert "embed" in calls[1]
        assert "embed" not in calls[2]
    _assert_safe_mentions(ctx)


@pytest.mark.parametrize(("size", "expected"), [(4, 10), (6 * 1024 * 1024, 4)])
async def test_cog_bulk_delete_caps(cog_context: Any, size: int, expected: int) -> None:
    ctx = cog_context
    _init_cog(ctx)
    messages = set(range(2, 14))
    data = b"x" * size
    for message_id in messages:
        entry = replace(
            snapshot(message_id),
            content=f"café {message_id}",
            created_at=NOW + timedelta(seconds=message_id),
            attachments=(replace(ATTACHMENT, size=size),),
        )
        assert await ctx.cache.store_snapshot(entry)
        assert await ctx.cache.store_attachment_bytes(1, message_id, 7, data)

    uploads: list[tuple[str, bytes]] = []
    embeds: list[discord.Embed] = []

    async def send(**kwargs: Any) -> None:
        files = [(file.filename, file.fp.read()) for file in kwargs.get("files", [])]
        assert len(files) <= 10
        assert sum(len(data) for _, data in files) <= 7_864_320
        uploads.extend(files)
        if "embed" in kwargs:
            embeds.append(kwargs["embed"])

    ctx.destination.send.side_effect = send
    ctx.payload.message_ids = messages
    ctx.payload.cached_messages = []
    await ctx.cog.on_raw_bulk_message_delete(ctx.payload)
    assert len(embeds) == 1
    assert embeds[0].color == discord.Color.dark_red()
    assert f"{12 - expected} omitted" in str(embeds[0].to_dict())
    assert uploads[0][0].endswith(".txt")
    transcript = uploads[0][1].decode("utf-8")
    assert transcript.index("café 2") < transcript.index("café 13")
    assert len(uploads) == expected + 1
    assert ctx.cache.message_count == 0
    _assert_safe_mentions(ctx)


async def test_cog_queue_and_unload(
    cog_context: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ctx = cog_context
    _init_cog(ctx)
    blocked = asyncio.Event()
    session = MagicMock(spec=aiohttp.ClientSession)
    count = 0

    async def download(url: str, **kwargs: Any) -> bytes:
        nonlocal count
        count += 1
        await blocked.wait()
        return b"data"

    monkeypatch.setattr(message_logs_cog, "download_discord_attachment", download)
    settings = Settings(message_log_cache_dir=tmp_path / "cache", enable_background_tasks=True)
    cog = message_logs_cog.MessageLogsCog(
        ctx.bot,
        ctx.resources,
        ctx.features,
        ctx.cache,
        settings=settings,
        http_session=session,
        clock=lambda: NOW,
    )
    await cog.cog_load()
    try:
        for message_id in range(2, 35):
            ctx.message.id = message_id
            await cog.on_message(ctx.message)
        tracked = list(cog._download_tasks.values())
        assert len(tracked) == 32
        assert count == 3
        assert any("queue" in record.message for record in caplog.records)
        assert cog._maintenance.is_running()
    finally:
        await cog.cog_unload()
    assert all(task.done() for task in tracked)
    assert not cog._download_tasks
    assert not cog._maintenance.is_running()
    session.close.assert_not_called()


async def test_cog_read_only_blocks_all_writes(cog_context: Any) -> None:
    ctx = cog_context
    _init_cog(ctx)
    assert await ctx.cache.store_snapshot(snapshot())
    settings = Settings(message_log_cache_dir=ctx.root, cutover_read_only=True)
    cache = MessageLogCache(ctx.root, clock=lambda: NOW)
    cog = message_logs_cog.MessageLogsCog(
        ctx.cog.bot, ctx.resources, ctx.features, cache, settings=settings
    )
    before = {path: path.read_bytes() for path in ctx.root.rglob("*") if path.is_file()}
    await cog.cog_load()
    try:
        assert not cog._maintenance.is_running()
        await cog.on_message(ctx.message)
        ctx.payload.data = {"content": "after"}
        await cog.on_raw_message_edit(ctx.payload)
        await cog.on_raw_message_delete(ctx.payload)
        ctx.payload.message_ids = {2}
        ctx.payload.cached_messages = []
        await cog.on_raw_bulk_message_delete(ctx.payload)
        assert ctx.destination.send.call_count == 3
        assert {path: path.read_bytes() for path in ctx.root.rglob("*") if path.is_file()} == before
        _assert_safe_mentions(ctx)
    finally:
        await cog.cog_unload()


async def test_cog_overlapping_edits_keep_before_and_after_in_order(cog_context: Any) -> None:
    ctx = cog_context
    _init_cog(ctx)
    assert await ctx.cache.store_snapshot(snapshot())
    first = SimpleNamespace(**vars(ctx.payload))
    second = SimpleNamespace(**vars(ctx.payload))
    first.data = {"content": "edit 1"}
    second.data = {"content": "edit 2"}
    await asyncio.gather(ctx.cog.on_raw_message_edit(first), ctx.cog.on_raw_message_edit(second))
    diffs = {}
    for call in ctx.destination.send.call_args_list:
        fields = {field.name: field.value for field in call.kwargs["embed"].fields}
        diffs[fields["After"]] = fields["Before"]
    assert diffs == {"edit 1": "before", "edit 2": "edit 1"}


@pytest.mark.parametrize(
    "listener_name", ["on_raw_message_edit", "on_raw_message_delete", "on_raw_bulk_message_delete"]
)
async def test_cog_rechecks_destination_after_download(
    cog_context: Any, monkeypatch: pytest.MonkeyPatch, listener_name: str
) -> None:
    ctx = cog_context
    _init_cog(ctx)
    started = asyncio.Event()
    release = asyncio.Event()

    async def download(url: str, **kwargs: Any) -> bytes:
        started.set()
        await release.wait()
        ctx.destination.permissions_for.return_value = discord.Permissions(view_channel=True)
        return b"data"

    monkeypatch.setattr(message_logs_cog, "download_discord_attachment", download)
    ctx.payload.data = {"content": "after"}
    ctx.payload.message_ids = {2}
    ctx.payload.cached_messages = []
    listener = getattr(ctx.cog, listener_name)
    try:
        await ctx.cog.on_message(ctx.message)
        await asyncio.wait_for(started.wait(), 1)
        event_task = asyncio.create_task(listener(ctx.payload))
        await asyncio.sleep(0)
        assert not event_task.done()
        release.set()
        await asyncio.wait_for(event_task, 2)
        ctx.destination.send.assert_not_called()
    finally:
        await ctx.cog.cog_unload()


@pytest.mark.parametrize("rewrite", ["snapshot", "attachment"])
async def test_cache_budgets_atomic_rewrite_peak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rewrite: str
) -> None:
    root = tmp_path / "cache"
    initial = MessageLogCache(root, clock=lambda: NOW)
    assert await initial.store_snapshot(snapshot(3, age=1))
    assert await initial.store_snapshot(snapshot())
    assert await initial.store_attachment_bytes(1, 2, 7, b"x" * 320)
    target_size = sum(path.stat().st_size for path in (root / "1" / "2").iterdir())
    limit = max(
        initial.total_bytes, target_size + (root / "1" / "2" / "meta.json").stat().st_size + 8
    )
    cache = MessageLogCache(root, max_total_bytes=limit, clock=lambda: NOW)

    atomic_replace = os.replace
    peaks: list[int] = []

    def record_peak(source: Path, destination: Path) -> None:
        peaks.append(sum(path.stat().st_size for path in root.rglob("*") if path.is_file()))
        atomic_replace(source, destination)

    monkeypatch.setattr(os, "replace", record_peak)
    if rewrite == "snapshot":
        assert await cache.store_snapshot(replace(snapshot(), content="edited"))
    else:
        assert await cache.store_attachment_bytes(1, 2, 7, b"y" * 320)
    assert peaks
    assert max(peaks) <= limit


async def test_cache_startup_tightens_existing_permissions(tmp_path: Path) -> None:
    root = tmp_path / "cache"
    cache = MessageLogCache(root, clock=lambda: NOW)
    assert await cache.store_snapshot(snapshot())
    assert await cache.store_attachment_bytes(1, 2, 7, b"data")
    paths = [root, *root.rglob("*")]
    for path in paths:
        path.chmod(0o777 if path.is_dir() else 0o666)
    readonly = MessageLogCache(root, clock=lambda: NOW, read_only=True)
    await readonly.startup_sweep()
    assert all(
        S_IMODE(path.stat().st_mode) == (0o777 if path.is_dir() else 0o666) for path in paths
    )
    restarted = MessageLogCache(root, clock=lambda: NOW)
    await restarted.startup_sweep()
    assert all(
        S_IMODE(path.stat().st_mode) == (0o700 if path.is_dir() else 0o600) for path in paths
    )
    assert await restarted.read_attachment_bytes(1, 2, 7) == b"data"


async def test_cache_allows_parent_alias_but_rejects_root_symlink(tmp_path: Path) -> None:
    parent = tmp_path / "real"
    parent.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(parent, target_is_directory=True)
    root = alias / "cache"
    assert await MessageLogCache(root, clock=lambda: NOW).store_snapshot(snapshot())
    assert (parent / "cache" / "1" / "2" / "meta.json").is_file()
    linked_root = alias / "linked-cache"
    linked_root.symlink_to(parent / "cache", target_is_directory=True)
    with pytest.raises(CacheSecurityError):
        await MessageLogCache(linked_root, clock=lambda: NOW).startup_sweep()


async def test_cog_downloads_attachments_added_during_active_download(
    cog_context: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = cog_context
    _init_cog(ctx)
    started = asyncio.Event()
    release = asyncio.Event()
    new_url = URL.replace("file.txt", "edited.txt")
    downloaded = []

    async def download(url: str, **kwargs: Any) -> bytes:
        downloaded.append(url)
        if url == URL:
            started.set()
            await release.wait()
        return b"data"

    monkeypatch.setattr(message_logs_cog, "download_discord_attachment", download)
    monkeypatch.setattr(message_logs_cog, "INFLIGHT_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(message_logs_cog, "MAX_QUEUED_DOWNLOAD_TASKS", 1)
    try:
        await ctx.cog.on_message(ctx.message)
        await asyncio.wait_for(started.wait(), 1)
        ctx.payload.data = {
            "attachments": [
                {"id": "7", "filename": "file.txt", "size": 4, "url": URL},
                {"id": "8", "filename": "edited.txt", "size": 4, "url": new_url},
            ]
        }
        await ctx.cog.on_raw_message_edit(ctx.payload)
        assert downloaded == [URL]
        release.set()
        await ctx.cog._wait_for_download(1, 2)
        assert await ctx.cache.read_attachment_bytes(1, 2, 8) == b"data"
        assert downloaded == [URL, new_url]
    finally:
        await ctx.cog.cog_unload()


async def test_cog_unload_cancels_delete_fallback_download(
    cog_context: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = cog_context
    _init_cog(ctx)
    started = asyncio.Event()
    cancelled = asyncio.Event()
    release = asyncio.Event()

    async def download(url: str, **kwargs: Any) -> bytes:
        started.set()
        try:
            await release.wait()
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return b"data"

    monkeypatch.setattr(message_logs_cog, "download_discord_attachment", download)
    ctx.payload.cached_message = ctx.message
    deletion = asyncio.create_task(ctx.cog.on_raw_message_delete(ctx.payload))
    try:
        await asyncio.wait_for(started.wait(), 1)
        await ctx.cog.cog_unload()
        assert cancelled.is_set()
        ctx.destination.send.assert_not_called()
    finally:
        release.set()
        await asyncio.gather(deletion, return_exceptions=True)
        await ctx.cog.cog_unload()


async def test_cog_delete_fallback_respects_queue_limit(
    cog_context: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = cog_context
    _init_cog(ctx)
    started = asyncio.Event()
    release = asyncio.Event()

    async def download(url: str, **kwargs: Any) -> bytes:
        started.set()
        await release.wait()
        return b"data"

    monkeypatch.setattr(message_logs_cog, "download_discord_attachment", download)
    monkeypatch.setattr(message_logs_cog, "MAX_QUEUED_DOWNLOAD_TASKS", 1)
    ctx.payload.cached_message = ctx.message
    deletion = asyncio.create_task(ctx.cog.on_raw_message_delete(ctx.payload))
    try:
        await asyncio.wait_for(started.wait(), 1)
        second = SimpleNamespace(
            **{
                **vars(ctx.payload),
                "message_id": 3,
                "cached_message": SimpleNamespace(**{**vars(ctx.message), "id": 3}),
            }
        )
        await asyncio.wait_for(ctx.cog.on_raw_message_delete(second), 0.3)
        assert ctx.destination.send.call_count == 1
        assert "files" not in ctx.destination.send.call_args.kwargs
    finally:
        release.set()
        await asyncio.gather(deletion, return_exceptions=True)
        await ctx.cog.cog_unload()


@pytest.mark.parametrize("status", [500, 413])
async def test_cog_bulk_transcript_survives_media_upload_failure(
    cog_context: Any, status: int
) -> None:
    ctx = cog_context
    _init_cog(ctx)
    assert await ctx.cache.store_snapshot(snapshot())
    assert await ctx.cache.store_attachment_bytes(1, 2, 7, b"data")
    ctx.payload.message_ids = {2}
    ctx.payload.cached_messages = []
    delivered = []

    async def send(content: str | None = None, **kwargs: Any) -> None:
        uploads = {file.filename: file.fp.read() for file in kwargs.get("files", [])}
        if any(name != "deleted-messages.txt" for name in uploads):
            raise discord.HTTPException(SimpleNamespace(status=status, reason="Upload failed"), "")
        delivered.append((content, kwargs.get("embed"), uploads))

    ctx.destination.send.side_effect = send
    await ctx.cog.on_raw_bulk_message_delete(ctx.payload)

    _, embed, uploads = delivered[0]
    assert "deleted-messages.txt" in uploads
    assert b"before" in uploads["deleted-messages.txt"]
    assert isinstance(embed, discord.Embed)
    assert "Recovered attachments: 1" in str(embed.to_dict())
    assert "re-uploaded" not in str(embed.to_dict())
    assert len(delivered) == 2
    failure_note = delivered[1][0]
    assert failure_note is not None
    assert "could not be uploaded" in failure_note
    _assert_safe_mentions(ctx)


async def test_cog_bulk_sends_truncated_utf8_transcript(cog_context: Any) -> None:
    ctx = cog_context
    _init_cog(ctx)
    ctx.message.content = "🙂" * (7_864_320 // 4)
    ctx.payload.message_ids = {2}
    ctx.payload.cached_messages = [ctx.message]
    delivered: list[tuple[str, bytes]] = []

    async def send(**kwargs: Any) -> None:
        delivered.extend((file.filename, file.fp.read()) for file in kwargs.get("files", []))

    ctx.destination.send.side_effect = send
    await ctx.cog.on_raw_bulk_message_delete(ctx.payload)

    [(name, data)] = delivered
    assert name == "deleted-messages.txt"
    assert len(data) <= 7_864_320
    transcript = data.decode("utf-8")
    assert "Message ID: 2" in transcript
    assert "🙂" in transcript
    assert "transcript truncated" in transcript.lower()
    _assert_safe_mentions(ctx)

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.db.migrations import upgrade_database
from marwie_bot.db.session import Database
from marwie_bot.features.tickets.operations import TicketOperations
from marwie_bot.features.tickets.permissions import TicketAccessError, TicketPrivacy
from marwie_bot.features.tickets.repository import SQLAlchemyTicketRepository
from marwie_bot.features.tickets.service import TicketService


def components_for(view: object) -> list[Any]:
    if not isinstance(view, discord.ui.View):
        return []
    return [discord.components.ActionRow(cast(Any, row)) for row in view.to_components()]


def update_fake_message(message: Any, **kwargs: object) -> None:
    if "embed" in kwargs:
        message.embeds = [kwargs["embed"]]
    if "view" in kwargs:
        message.components = components_for(kwargs["view"])


@pytest.fixture
async def panel_env(tmp_path: Path) -> AsyncIterator[SimpleNamespace]:
    url = f"sqlite+aiosqlite:///{tmp_path / 'panel.db'}"
    await upgrade_database(url)
    db = Database(url)
    repo = SQLAlchemyTicketRepository(db)
    service = TicketService(repo)
    guild = MagicMock(spec=discord.Guild, id=1)
    guild.me.id = 99
    channel = MagicMock(spec=discord.TextChannel, id=10, guild=guild)
    channel.topic = None
    channel.permissions_for.return_value = discord.Permissions.all()
    messages: dict[int, SimpleNamespace] = {}

    async def history(**_: object) -> AsyncIterator[SimpleNamespace]:
        for message in list(messages.values()):
            yield message

    async def send(**kwargs: object) -> SimpleNamespace:
        embed = kwargs["embed"]
        message = SimpleNamespace(
            id=100 + len(messages),
            author=SimpleNamespace(id=99),
            embeds=[embed],
            components=components_for(kwargs.get("view")),
            channel=channel,
            guild=guild,
            edit=AsyncMock(),
        )

        async def edit_message(**options: object) -> None:
            update_fake_message(message, **options)

        message.edit.side_effect = edit_message
        messages[message.id] = message
        return message

    channel.history.side_effect = history
    channel.send = AsyncMock(side_effect=send)
    channel.fetch_message = AsyncMock(side_effect=lambda ident: messages[ident])
    resources = MagicMock()
    resources.get = AsyncMock(return_value=SimpleNamespace(discord_id=10))
    resources.list_for_guild = AsyncMock(
        return_value=[SimpleNamespace(key=ResourceKey.TICKET_PANEL, discord_id=10)]
    )
    features = MagicMock()
    features.get = AsyncMock(
        return_value=SimpleNamespace(feature=FeatureName.TICKETS, enabled=True)
    )
    privacy = MagicMock(spec=TicketPrivacy)
    privacy.channel = AsyncMock(return_value=channel)
    privacy.setup = AsyncMock()
    ops = TicketOperations(service, repo, resources, features, privacy, read_only=False)
    from marwie_bot.features.tickets.views import (
        TicketPersistentPanel,
        TicketStaffView,
        ticket_item_type,
    )

    select_callback, staff_callback = AsyncMock(), AsyncMock()
    item_type = ticket_item_type(select_callback, staff_callback)
    ops.panel_view = lambda types, marker: TicketPersistentPanel(
        types, select_callback, marker=marker, item_type=item_type
    )
    ops.staff_view = lambda record: TicketStaffView(record, staff_callback, item_type=item_type)
    try:
        yield SimpleNamespace(
            ops=ops, repo=repo, guild=guild, channel=channel, messages=messages, resources=resources
        )
    finally:
        await db.close()


async def test_panel_refresh_concurrent_uses_one_message(panel_env: SimpleNamespace) -> None:
    first, second = await asyncio.gather(
        panel_env.ops.refresh_panel(panel_env.guild),
        panel_env.ops.refresh_panel(panel_env.guild),
    )
    assert first == second
    panel_env.channel.send.assert_awaited_once()
    state = await panel_env.repo.guild_state(1)
    assert state is not None
    assert state.panel_message_id == first["message_id"]
    assert not state.panel_pending
    panel_env.messages[state.panel_message_id].edit.assert_awaited_once()


async def test_panel_adopts_unique_pending_marker_after_crash(panel_env: SimpleNamespace) -> None:
    marker = "abc123"
    await panel_env.repo.patch_guild(
        1, panel_channel_id=10, panel_marker=marker, panel_pending=True
    )
    embed = discord.Embed(title="Support tickets")
    embed.set_footer(text=f"marwie:ticket-panel:v2:{marker}")
    await panel_env.channel.send(embed=embed)
    panel_env.channel.send.reset_mock()
    result = await panel_env.ops.refresh_panel(panel_env.guild)
    assert result["message_id"] == 100
    panel_env.channel.send.assert_not_awaited()


async def test_panel_ambiguous_or_multiple_markers_never_repost(panel_env: SimpleNamespace) -> None:
    marker = "abc123"
    await panel_env.repo.patch_guild(
        1, panel_channel_id=10, panel_marker=marker, panel_pending=True
    )
    with pytest.raises(TicketAccessError, match="unverified"):
        await panel_env.ops.refresh_panel(panel_env.guild)
    panel_env.channel.send.assert_not_awaited()
    embed = discord.Embed(title="Support tickets")
    embed.set_footer(text=f"marwie:ticket-panel:v2:{marker}")
    await panel_env.channel.send(embed=embed)
    await panel_env.channel.send(embed=embed)
    panel_env.channel.send.reset_mock()
    with pytest.raises(TicketAccessError, match="Multiple"):
        await panel_env.ops.refresh_panel(panel_env.guild)
    panel_env.channel.send.assert_not_awaited()


async def test_panel_requires_explicit_adoption_of_legacy_controls(
    panel_env: SimpleNamespace,
) -> None:
    message = await panel_env.channel.send(embed=discord.Embed(title="Support tickets"))
    message.components = [
        SimpleNamespace(children=[SimpleNamespace(custom_id="marwie:ticket:open")])
    ]
    panel_env.channel.send.reset_mock()
    with pytest.raises(TicketAccessError, match="adopt-panel"):
        await panel_env.ops.refresh_panel(panel_env.guild)
    panel_env.channel.send.assert_not_awaited()
    adopted = await panel_env.ops.adopt_panel(panel_env.guild, message.id)
    assert adopted["message_id"] == message.id
    panel_env.channel.send.assert_not_awaited()


@pytest.mark.parametrize("drift", ["none", "before_send", "after_send", "header_retry"])
async def test_open_ticket_uses_one_explicit_private_create_and_durable_header(
    panel_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, drift: str
) -> None:
    from marwie_bot.features.tickets.permissions import TicketSetup

    ops, guild, repo = panel_env.ops, panel_env.guild, panel_env.repo
    guild.default_role.id = 1
    category = MagicMock(spec=discord.CategoryChannel, id=50, guild=guild)
    category.permissions_for.return_value = discord.Permissions.all()
    role = MagicMock(spec=discord.Role, id=90, guild=guild)
    opener = MagicMock(spec=discord.Member, id=20, guild=guild)
    bot = MagicMock(spec=discord.Member, id=99, guild=guild)
    setup = TicketSetup(category, role, panel_env.channel, panel_env.channel, bot)
    ops.privacy.setup.return_value = setup
    ops.privacy.member.return_value = opener
    channels: dict[int, MagicMock] = {}
    headers: list[SimpleNamespace] = []
    changed = False
    unsafe = MagicMock(spec=discord.TextChannel, id=200, guild=guild)

    async def create(name: str, **kwargs: object) -> MagicMock:
        channel = MagicMock(spec=discord.TextChannel, id=200, guild=guild)
        channel.topic = kwargs["topic"]
        channel.category_id = 50
        unsafe.topic = channel.topic
        unsafe.category_id = 50

        async def history(**_: object) -> AsyncIterator[SimpleNamespace]:
            nonlocal changed
            if drift == "before_send":
                changed = True
            for message in headers:
                yield message

        async def send(**options: object) -> SimpleNamespace:
            nonlocal changed
            if drift == "after_send":
                changed = True
            if drift == "header_retry" and not headers and channel.send.await_count == 1:
                raise discord.HTTPException(
                    MagicMock(status=503, reason="Unavailable"), "interrupted publication"
                )
            message = SimpleNamespace(
                id=300,
                author=SimpleNamespace(id=99),
                embeds=[options["embed"]],
                role_mentions=[role],
                components=components_for(options.get("view")),
                edit=AsyncMock(),
            )
            message.edit.side_effect = lambda **kwargs: update_fake_message(message, **kwargs)
            headers.append(message)
            return message

        channel.history.side_effect = history
        channel.send = AsyncMock(side_effect=send)
        channel.fetch_message = AsyncMock(
            side_effect=lambda ident: next(item for item in headers if item.id == ident)
        )

        async def edit_channel(**kwargs: object) -> MagicMock:
            if "topic" in kwargs:
                channel.topic = kwargs["topic"]
            return channel

        channel.edit = AsyncMock(side_effect=edit_channel)
        channels[channel.id] = channel
        return channel

    guild.create_text_channel = AsyncMock(side_effect=create)
    guild.fetch_channels = AsyncMock(side_effect=lambda: list(channels.values()))
    ops.privacy.channel.side_effect = lambda g, ident: (
        unsafe if ident == 200 and changed else channels.get(ident, panel_env.channel)
    )

    def verify(channel: object, *args: object, **kwargs: object) -> None:
        if channel is unsafe:
            raise TicketAccessError("Ticket permissions changed.")

    monkeypatch.setattr("marwie_bot.features.tickets.operations.verify_ticket_access", verify)
    await repo.upsert_type(1, "help", "Help", "Details")
    panel = await ops.refresh_panel(guild)
    if drift != "none":
        with pytest.raises(TicketAccessError, match=r"permissions changed|pending verification"):
            await ops.open_ticket(
                guild, 20, panel["channel_id"], panel["message_id"], "help", "Subject", "Details"
            )
        record = await repo.get_by_channel(200)
        assert record is not None
        assert record.status == "provisioning"
        assert channels[200].send.await_count == (0 if drift == "before_send" else 1)
        if drift == "header_retry":
            ops.privacy.administrator.return_value = True
            await ops.repair_ticket(guild, record.id, actor_id=21)
            opened = await repo.get_by_channel(200)
            assert opened.status == "open"
            assert channels[200].send.await_count == 2
            assert channels[200].send.call_args.kwargs["allowed_mentions"].roles is False
        return
    reply = await ops.open_ticket(
        guild, 20, panel["channel_id"], panel["message_id"], "help", "Subject", "Details"
    )
    assert reply == "Ticket created: <#200>."
    repeated = await ops.open_ticket(
        guild, 20, panel["channel_id"], panel["message_id"], "help", "Subject", "Details"
    )
    assert "already have an active ticket" in repeated
    guild.create_text_channel.assert_awaited_once()
    kwargs = guild.create_text_channel.call_args.kwargs
    assert kwargs["topic"].startswith("marwie:ticket:v2:")
    assert kwargs["overwrites"][guild.default_role].view_channel is False
    channels[200].send.assert_awaited_once()
    record = await repo.get_by_channel(200)
    assert record is not None
    assert record.status == "open"
    assert record.header_message_id == 300
    assert record.subject is None
    assert record.description is None
    assert headers[0].embeds[0].footer.text is None
    assert "Subject:" not in headers[0].embeds[0].description
    assert channels[200].topic == "Private support ticket"


async def test_intake_rejects_stale_panel_and_paused_type_before_creation(
    panel_env: SimpleNamespace,
) -> None:
    with pytest.raises(TicketAccessError, match="outdated"):
        await panel_env.ops.open_ticket(panel_env.guild, 20, 10, 999, "help", "Subject", "Details")
    panel_env.guild.create_text_channel.assert_not_awaited()
    with pytest.raises(TicketAccessError, match="subject"):
        await panel_env.ops.open_ticket(panel_env.guild, 20, 10, 999, "help", " ", "Details")


@pytest.fixture
async def staff_env(panel_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    from marwie_bot.features.tickets.permissions import TicketSetup, private_overwrites

    ops, guild, repo = panel_env.ops, panel_env.guild, panel_env.repo
    guild.owner_id = 1000
    guild.default_role.id = 1
    category = MagicMock(spec=discord.CategoryChannel, id=50, guild=guild)
    role = MagicMock(spec=discord.Role, id=90, guild=guild)
    opener = MagicMock(spec=discord.Member, id=20, guild=guild)
    opener.guild_permissions = discord.Permissions.none()
    bot = MagicMock(spec=discord.Member, id=99, guild=guild)
    staff = MagicMock(spec=discord.Member, id=21, guild=guild)
    staff.guild_permissions = discord.Permissions.none()
    staff.roles = [role]
    setup = TicketSetup(category, role, panel_env.channel, panel_env.channel, bot)
    ops.privacy.setup.return_value = setup
    ops.privacy.staff_setup.return_value = setup
    ops.privacy.export_setup.return_value = setup
    ops.privacy.member.side_effect = lambda g, ident: opener if ident == 20 else staff
    ops.privacy.staff.return_value = staff
    await repo.upsert_type(1, "help", "Help", "Details")
    reservation = await repo.reserve(1, 20, "help", 90, "Subject", "Details")
    record = reservation.ticket
    assert record is not None
    record = await repo.attach_channel(1, record.id, record.version, 200)
    assert record is not None
    record = await repo.finish_open(1, record.id, record.version, 300)
    assert record is not None
    channel = MagicMock(spec=discord.TextChannel, id=200, guild=guild)
    channel.topic = "marwie:ticket:v2:" + record.operation_marker
    channel.category_id = 50
    channel.overwrites = private_overwrites(guild, role, 20, bot)
    embed = discord.Embed(title="Ticket", description="Private subject")
    embed.set_footer(text="marwie:ticket-header:v2:" + record.operation_marker)
    header = MagicMock(spec=discord.Message, id=300, author=SimpleNamespace(id=99), embeds=[embed])
    header.components = []
    header.edit = AsyncMock(side_effect=lambda **kwargs: update_fake_message(header, **kwargs))
    channel.fetch_message = AsyncMock(return_value=header)
    ops.privacy.channel.return_value = channel
    ops.privacy.channel.side_effect = None

    def verify(
        ch: MagicMock, g: object, r: object, b: object, ident: int, *, closed: bool, **kw: object
    ) -> None:
        value = next(overwrite for target, overwrite in ch.overwrites.items() if target.id == ident)
        if value.view_channel is not (not closed) or value.send_messages is not (not closed):
            raise TicketAccessError("Permission mismatch.")

    async def edit(**kwargs: object) -> MagicMock:
        if "overwrites" in kwargs:
            channel.overwrites = kwargs["overwrites"]
        if "topic" in kwargs:
            channel.topic = kwargs["topic"]
        return channel

    monkeypatch.setattr("marwie_bot.features.tickets.operations.verify_ticket_access", verify)
    channel.edit = AsyncMock(side_effect=edit)
    return SimpleNamespace(
        ops=ops,
        repo=repo,
        guild=guild,
        record=record,
        channel=channel,
        header=header,
        staff=staff,
        opener=opener,
    )


async def test_staff_transition_verifies_overwrite_before_releasing_slot(
    staff_env: SimpleNamespace,
) -> None:
    e = staff_env
    reply = await e.ops.staff_action(e.guild, 21, 200, 300, "claim")
    assert "claimed" in reply.lower()
    reply = await e.ops.staff_action(e.guild, 22, 200, 300, "claim")
    assert "already" in reply.lower()
    current = await e.repo.get(1, e.record.id)
    assert current.claimed_by == 21
    e.channel.edit.side_effect = discord.Forbidden(
        MagicMock(status=403, reason="Forbidden"), "denied"
    )
    with pytest.raises(TicketAccessError, match="pending"):
        await e.ops.staff_action(
            e.guild, 21, 200, 300, "close", reason="done", version=current.version
        )
    pending = await e.repo.get(1, e.record.id)
    assert pending.status == "claimed"
    assert pending.pending_action == "close"
    assert await e.repo.find_active_for_user(1, 20) is not None
    assert await e.repo.exports_for_ticket(1, e.record.id) == []


async def test_staff_close_reopen_preserves_history_and_channel(staff_env: SimpleNamespace) -> None:
    e = staff_env
    await e.ops.staff_action(e.guild, 21, 200, 300, "claim")
    current = await e.repo.get(1, e.record.id)
    with pytest.raises(TicketAccessError, match="changed"):
        await e.ops.staff_action(e.guild, 21, 200, 300, "close", version=e.record.version)
    await e.ops.staff_action(e.guild, 21, 200, 300, "close", version=current.version)
    closed = await e.repo.get(1, e.record.id)
    assert closed.status == "closed"
    assert await e.repo.find_active_for_user(1, 20) is None
    exports = await e.repo.exports_for_ticket(1, e.record.id)
    assert len(exports) == 1
    assert exports[0].status == "pending"
    with pytest.raises(TicketAccessError, match="pending"):
        await e.ops.staff_action(e.guild, 21, 200, 300, "reopen")
    await e.repo.set_export_outcome(1, exports[0].id, "failed", expected="pending")
    await e.ops.staff_action(e.guild, 21, 200, 300, "reopen")
    reopened = await e.repo.get(1, e.record.id)
    assert reopened.status == "open"
    assert reopened.claimed_by is None
    assert reopened.channel_id == 200
    assert len(await e.repo.exports_for_ticket(1, e.record.id)) == 1
    e.guild.create_text_channel.assert_not_awaited()
    e.channel.delete.assert_not_awaited()
    assert all("name" not in call.kwargs for call in e.channel.edit.await_args_list)


async def test_staff_forged_header_and_revoked_permission_are_rejected(
    staff_env: SimpleNamespace,
) -> None:
    e = staff_env
    with pytest.raises(TicketAccessError, match="header"):
        await e.ops.staff_action(e.guild, 21, 200, 301, "claim")
    e.ops.privacy.staff.side_effect = TicketAccessError("Support role required.")
    with pytest.raises(TicketAccessError, match="Support role"):
        await e.ops.staff_action(e.guild, 21, 200, 300, "close")
    e.channel.edit.assert_not_awaited()


async def prepare_export(
    e: SimpleNamespace, *, fail: bool = False
) -> tuple[MagicMock, dict[int, object]]:
    e.guild.filesize_limit = 3000
    e.ops.message_content = True
    await e.ops.staff_action(e.guild, 21, 200, 300, "close")
    from datetime import UTC, datetime

    items = [
        SimpleNamespace(
            id=i,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            author=SimpleNamespace(id=20),
            content="Text " * 100,
            reference=None,
            attachments=[],
            embeds=[],
            stickers=[],
        )
        for i in range(1, 12)
    ]

    async def history(**kwargs: object) -> AsyncIterator[SimpleNamespace]:
        for item in items[-1:] if kwargs.get("limit") == 1 else items:
            yield item

    e.channel.history.side_effect = history
    setup = e.ops.privacy.setup.return_value
    logs = setup.logs
    sent: dict[int, object] = {}

    async def upload(**kwargs: Any) -> SimpleNamespace:
        if fail and sent:
            raise discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "denied")
        file = kwargs["file"]
        message = SimpleNamespace(
            id=500 + len(sent),
            author=SimpleNamespace(id=99),
            embeds=[kwargs["embed"]],
            attachments=[
                SimpleNamespace(
                    id=600 + len(sent), filename=file.filename, size=len(file.fp.read())
                )
            ],
        )
        sent[message.id] = message
        return message

    logs.send = AsyncMock(side_effect=upload)
    logs.fetch_message = AsyncMock(side_effect=lambda ident: sent[ident])

    async def log_history(**kwargs: object) -> AsyncIterator[object]:
        for item in sent.values():
            yield item

    logs.history.side_effect = log_history
    return logs, sent


@pytest.mark.parametrize("fail", [False, True])
async def test_export_verifies_all_parts_and_preserves_partial_attempt(
    staff_env: SimpleNamespace, fail: bool
) -> None:
    e = staff_env
    logs, sent = await prepare_export(e, fail=fail)
    reply = await e.ops.process_export(e.guild, e.record.id)
    export = (await e.repo.exports_for_ticket(1, e.record.id))[-1]
    assert export.status == ("failed" if fail else "delivered")
    assert export.message_count == 11
    assert export.capture_boundary == 11
    assert len(export.part_refs) > 1
    assert "Keep the ticket channel" in reply if fail else "Transcript saved" in reply
    assert sum("message_id" in part for part in export.part_refs) == len(sent)
    e.channel.delete.assert_not_awaited()
    before = logs.send.await_count
    await e.ops.process_export(e.guild, e.record.id)
    assert logs.send.await_count == before


async def test_export_recovers_lost_upload_response_without_duplicate_post(
    staff_env: SimpleNamespace,
) -> None:
    e = staff_env
    logs, sent = await prepare_export(e)
    # Deliver all parts, then simulate a lost final reference by restoring an in-flight attempt.
    original = logs.send.side_effect

    async def lose_response(**kwargs: Any) -> SimpleNamespace:
        message = await original(**kwargs)
        assert isinstance(message, SimpleNamespace)
        if len(sent) == 3:
            raise discord.HTTPException(
                MagicMock(status=503, reason="Unavailable"), "lost response"
            )
        return message

    logs.send.side_effect = lose_response
    await e.ops.process_export(e.guild, e.record.id)
    export = (await e.repo.exports_for_ticket(1, e.record.id))[-1]
    assert export.status == "ambiguous"
    before = logs.send.await_count
    await e.ops.process_export(e.guild, e.record.id)
    assert logs.send.await_count == before
    recovered = (await e.repo.exports_for_ticket(1, e.record.id))[-1]
    assert recovered.status in ("delivered", "failed")
    assert sum("message_id" in part for part in recovered.part_refs) == len(sent)


async def test_close_race_and_reopen_competing_active_slot(staff_env: SimpleNamespace) -> None:
    e = staff_env
    first, second = await asyncio.gather(
        e.ops.staff_action(e.guild, 21, 200, 300, "close"),
        e.ops.staff_action(e.guild, 21, 200, 300, "close"),
    )
    assert any("Ticket closed." in reply for reply in (first, second))
    assert any("already closed" in reply for reply in (first, second))
    exports = await e.repo.exports_for_ticket(1, e.record.id)
    assert len(exports) == 1
    await e.repo.set_export_outcome(1, exports[0].id, "failed", expected="pending")
    competing = await e.repo.reserve(1, 20, "help", 90, "Another", "Details")
    assert competing.created
    with pytest.raises(TicketAccessError, match="another active"):
        await e.ops.staff_action(e.guild, 21, 200, 300, "reopen")
    assert sum("overwrites" in call.kwargs for call in e.channel.edit.await_args_list) == 1
    assert sum("topic" in call.kwargs for call in e.channel.edit.await_args_list) == 1


@pytest.mark.parametrize("case", ["departed", "admin", "lookup-error", "missing-log"])
async def test_close_access_outcomes(staff_env: SimpleNamespace, case: str) -> None:
    e = staff_env
    if case == "departed":
        e.ops.privacy.member.side_effect = None
        e.ops.privacy.member.return_value = None
    elif case == "admin":
        e.opener.guild_permissions = discord.Permissions.all()
    elif case == "lookup-error":
        e.ops.privacy.member.side_effect = discord.HTTPException(
            MagicMock(status=503, reason="Unavailable"), "lookup failed"
        )
    else:
        e.ops.privacy.setup.side_effect = TicketAccessError("Log unavailable.")
    if case == "lookup-error":
        with pytest.raises((discord.HTTPException, TicketAccessError)):
            await e.ops.staff_action(e.guild, 21, 200, 300, "close")
        assert await e.repo.find_active_for_user(1, 20) is not None
        e.channel.edit.assert_not_awaited()
        return
    reply = await e.ops.staff_action(e.guild, 21, 200, 300, "close")
    assert "Ticket closed." in reply
    if case == "missing-log":
        assert await e.repo.find_active_for_user(1, 20) is None
        return
    if case == "admin":
        assert "administrators can still access" in reply
    else:
        overwrites = next(
            call.kwargs["overwrites"]
            for call in reversed(e.channel.edit.await_args_list)
            if "overwrites" in call.kwargs
        )
        target = next(key for key in overwrites if key.id == 20)
        assert isinstance(target, discord.Object)
        assert overwrites[target].view_channel is False
        exports = await e.repo.exports_for_ticket(1, e.record.id)
        await e.repo.set_export_outcome(1, exports[-1].id, "failed", expected="pending")
        with pytest.raises(TicketAccessError, match="no longer"):
            await e.ops.staff_action(e.guild, 21, 200, 300, "reopen")


async def test_retry_after_verified_delivery_creates_new_attempt(
    staff_env: SimpleNamespace,
) -> None:
    e = staff_env
    _, sent = await prepare_export(e)
    await e.ops.process_export(e.guild, e.record.id)
    first = (await e.repo.exports_for_ticket(1, e.record.id))[-1]
    assert first.status == "delivered"
    await e.ops.retry_transcript(e.guild, 21, 200, 300)
    exports = await e.repo.exports_for_ticket(1, e.record.id)
    assert len(exports) == 2
    assert exports[0] == first
    assert exports[1].status == "delivered"
    assert exports[1].attempt == 2
    assert len(sent) == len(first.part_refs) * 2


async def test_panel_adoption_recovers_before_edit(panel_env: SimpleNamespace) -> None:
    e = panel_env
    message = await e.channel.send(embed=discord.Embed(title="Support tickets"))
    message.components = [
        SimpleNamespace(children=[SimpleNamespace(custom_id="marwie:ticket:open")])
    ]
    e.channel.send.reset_mock()
    message.edit.side_effect = discord.HTTPException(
        MagicMock(status=503, reason="Unavailable"), "interrupted edit"
    )
    with pytest.raises(discord.HTTPException):
        await e.ops.adopt_panel(e.guild, message.id)
    state = await e.repo.guild_state(1)
    assert state.panel_pending
    assert state.panel_message_id == message.id
    message.edit.side_effect = None
    result = await e.ops.refresh_panel(e.guild)
    assert result["message_id"] == message.id
    assert not (await e.repo.guild_state(1)).panel_pending
    e.channel.send.assert_not_awaited()


async def test_release_reserved_creation_requires_admin_and_authoritative_absence(
    panel_env: SimpleNamespace,
) -> None:
    e = panel_env
    await e.repo.upsert_type(1, "help", "Help", "Details")
    reservation = await e.repo.reserve(1, 20, "help", 90, "Subject", "Details")
    record = reservation.ticket
    assert record is not None
    e.ops.privacy.member.return_value = MagicMock(spec=discord.Member, id=21, guild=e.guild)
    e.ops.privacy.administrator.return_value = False
    e.guild.fetch_channels = AsyncMock(return_value=[])
    with pytest.raises(TicketAccessError, match="Administrator"):
        await e.ops.release_creation(e.guild, record.id, 21)
    e.guild.fetch_channels.assert_not_awaited()
    e.ops.privacy.administrator.return_value = True
    e.guild.fetch_channels.side_effect = discord.Forbidden(
        MagicMock(status=403, reason="Forbidden"), "unavailable"
    )
    with pytest.raises(discord.Forbidden):
        await e.ops.release_creation(e.guild, record.id, 21)
    e.guild.fetch_channels.side_effect = None
    channel = MagicMock(spec=discord.TextChannel, name="synthetic", id=200, guild=e.guild)
    channel.name = f"ticket-{record.id}"
    channel.topic = None
    e.guild.fetch_channels.return_value = [channel]
    with pytest.raises(TicketAccessError, match="channel"):
        await e.ops.release_creation(e.guild, record.id, 21)
    assert await e.repo.find_active_for_user(1, 20) is not None
    channel.name = "unrelated"
    channel.topic = "marwie:ticket:v2:" + str(record.operation_marker)
    with pytest.raises(TicketAccessError, match="channel"):
        await e.ops.release_creation(e.guild, record.id, 21)
    e.guild.fetch_channels.return_value = []
    await e.ops.release_creation(e.guild, record.id, 21)
    assert await e.repo.find_active_for_user(1, 20) is None
    failed = await e.repo.get(1, record.id)
    assert failed.status == "failed"
    assert (await e.repo.reserve(1, 20, "help", 90, "New", "Details")).created
    e.guild.create_text_channel.assert_not_awaited()


async def test_export_readback_failure_is_ambiguous_and_reconciles_without_reposting(
    staff_env: SimpleNamespace,
) -> None:
    e = staff_env
    logs, sent = await prepare_export(e)
    original = logs.fetch_message.side_effect
    # Single-part export, so recovery can verify the entire accepted upload.
    e.guild.filesize_limit = 1000000
    logs.fetch_message.side_effect = discord.Forbidden(
        MagicMock(status=403, reason="Forbidden"), "unavailable read-back"
    )
    await e.ops.process_export(e.guild, e.record.id)
    export = (await e.repo.exports_for_ticket(1, e.record.id))[-1]
    assert export.status == "ambiguous"
    assert len(sent) == 1
    assert await e.repo.retry_export(1, e.record.id) is None
    logs.fetch_message.side_effect = original
    reply = await e.ops.retry_transcript(e.guild, 21, 200, 300)
    assert "Transcript saved" in reply
    assert logs.send.await_count == 1
    assert len(await e.repo.exports_for_ticket(1, e.record.id)) == 1


async def test_truncated_export_search_stays_ambiguous(staff_env: SimpleNamespace) -> None:
    e = staff_env
    logs, sent = await prepare_export(e)
    e.guild.filesize_limit = 1000000
    original = logs.send.side_effect

    async def lose_response(**kwargs: Any) -> SimpleNamespace:
        await original(**kwargs)
        raise discord.HTTPException(MagicMock(status=503, reason="Unavailable"), "lost response")

    logs.send.side_effect = lose_response
    await e.ops.process_export(e.guild, e.record.id)
    assert len(sent) == 1

    async def truncated_history(**kwargs: object) -> AsyncIterator[SimpleNamespace]:
        for i in range(5001):
            yield SimpleNamespace(
                id=10000 + i, author=SimpleNamespace(id=999), embeds=[], attachments=[]
            )

    logs.history.side_effect = truncated_history
    await e.ops.process_export(e.guild, e.record.id)
    export = (await e.repo.exports_for_ticket(1, e.record.id))[-1]
    assert export.status == "ambiguous"
    assert await e.repo.retry_export(1, e.record.id) is None
    assert logs.send.await_count == 1


async def test_capture_error_updates_header_and_retains_durable_repair_on_edit_failure(
    staff_env: SimpleNamespace,
) -> None:
    e = staff_env
    await prepare_export(e)

    async def unavailable(**kwargs: object) -> AsyncIterator[SimpleNamespace]:
        if kwargs.get("limit") == 1:
            yield SimpleNamespace(id=11)
        else:
            raise discord.Forbidden(
                MagicMock(status=403, reason="Forbidden"), "history unavailable"
            )

    e.channel.history.side_effect = unavailable
    e.header.edit.side_effect = discord.HTTPException(
        MagicMock(status=503, reason="Unavailable"), "edit unavailable"
    )
    reply = await e.ops.process_export(e.guild, e.record.id)
    assert "failed" in reply
    export = (await e.repo.exports_for_ticket(1, e.record.id))[-1]
    assert export.status == "failed"
    record = await e.repo.get(1, e.record.id)
    assert record.pending_phase == "header_update"
    e.header.edit.side_effect = None
    await e.ops.repair_ticket(e.guild, e.record.id)
    embed = e.header.edit.await_args.kwargs["embed"]
    assert any(field.name == "Transcript" and "failed" in field.value for field in embed.fields)
    assert (await e.repo.get(1, e.record.id)).pending_phase is None


async def test_missing_log_does_not_block_closure_and_export_failure_updates_header(
    staff_env: SimpleNamespace,
) -> None:
    e = staff_env
    # A real export configuration failure must be distinct from the reviewed staff role.
    e.ops.privacy.setup.side_effect = TicketAccessError("Log unavailable.")
    e.ops.privacy.export_setup.side_effect = TicketAccessError("Log unavailable.")
    reply = await e.ops.staff_action(e.guild, 21, 200, 300, "close")
    assert "Ticket closed." in reply
    assert await e.repo.find_active_for_user(1, 20) is None
    reply = await e.ops.process_export(e.guild, e.record.id)
    assert "failed" in reply
    assert (await e.repo.exports_for_ticket(1, e.record.id))[-1].status == "failed"
    embed = e.header.edit.await_args.kwargs["embed"]
    assert any(field.name == "Transcript" and "failed" in field.value for field in embed.fields)


async def test_ambiguous_creation_cannot_be_released_from_an_empty_listing(
    panel_env: SimpleNamespace,
) -> None:
    e = panel_env
    await e.repo.upsert_type(1, "help", "Help", "Details")
    record = (await e.repo.reserve(1, 20, "help", 90, "Subject", "Details")).ticket
    assert record is not None
    pending = await e.repo.patch_ticket(1, record.id, record.version, pending_phase="creating")
    assert pending is not None
    e.ops.privacy.member.return_value = MagicMock(spec=discord.Member, id=21, guild=e.guild)
    e.ops.privacy.administrator.return_value = True
    e.guild.fetch_channels = AsyncMock(return_value=[])
    with pytest.raises(TicketAccessError, match=r"uncertain|ambiguous|may already"):
        await e.ops.release_creation(e.guild, record.id, 21)
    assert await e.repo.find_active_for_user(1, 20) is not None
    assert not (await e.repo.reserve(1, 20, "help", 90, "New", "Details")).created


async def test_confirmed_panel_retry_can_republish_an_absent_message(
    panel_env: SimpleNamespace,
) -> None:
    e = panel_env
    await e.repo.patch_guild(
        1, panel_channel_id=10, panel_marker="pending-marker", panel_pending=True
    )
    with pytest.raises(TicketAccessError, match="unverified"):
        await e.ops.refresh_panel(e.guild)
    e.channel.send.assert_not_awaited()
    result = await e.ops.refresh_panel(e.guild, retry_missing=True)
    assert result["message_id"] == 100
    e.channel.send.assert_awaited_once()
    assert not (await e.repo.guild_state(1)).panel_pending


async def test_panel_compact_footer_refreshes_existing_legacy_message(
    panel_env: SimpleNamespace,
) -> None:
    e = panel_env
    marker = "00112233445546778899aabbccddeeff"
    legacy = discord.Embed(title="Support tickets").set_footer(
        text="marwie:ticket-panel:v2:" + marker
    )
    message = await e.channel.send(embed=legacy)
    await e.repo.patch_guild(
        1,
        panel_channel_id=10,
        panel_message_id=message.id,
        panel_marker=marker,
        panel_pending=False,
    )
    e.channel.send.reset_mock()
    assert (await e.ops.refresh_panel(e.guild))["message_id"] == message.id
    edited = message.edit.call_args.kwargs["embed"]
    assert edited.footer.text is None
    message.embeds = [edited]
    assert (await e.ops.refresh_panel(e.guild))["message_id"] == message.id
    e.channel.send.assert_not_awaited()
    assert (await e.repo.guild_state(1)).panel_marker == marker


async def test_panel_compact_publication_and_pending_recovery(
    panel_env: SimpleNamespace,
) -> None:
    e = panel_env
    result = await e.ops.refresh_panel(e.guild)
    msg = e.messages[result["message_id"]]
    state = await e.repo.guild_state(1)
    assert state is not None
    assert state.panel_marker
    assert msg.embeds[0].footer.text is None
    assert any(
        state.panel_marker in child.custom_id for row in msg.components for child in row.children
    )
    await e.repo.patch_guild(1, panel_message_id=None, panel_pending=True)
    e.channel.send.reset_mock()
    assert (await e.ops.refresh_panel(e.guild))["message_id"] == msg.id
    e.channel.send.assert_not_awaited()
    assert not (await e.repo.guild_state(1)).panel_pending


@pytest.mark.parametrize("legacy_format", ["full", "compact"])
async def test_panel_mixed_marker_formats_still_block_duplicates(
    panel_env: SimpleNamespace,
    legacy_format: str,
) -> None:
    e = panel_env
    marker = "00112233445546778899aabbccddeeff"
    await e.repo.patch_guild(1, panel_channel_id=10, panel_marker=marker, panel_pending=True)
    legacy = discord.Embed(title="Support tickets").set_footer(
        text=(
            "marwie:ticket-panel:v2:" + marker
            if legacy_format == "full"
            else "Panel: ABEiM0RVRneImaq7zN3u_w"
        )
    )
    embed, view = await e.ops._render_panel(e.guild, marker)
    await e.channel.send(embed=legacy)
    await e.channel.send(embed=embed, view=view)
    e.channel.send.reset_mock()
    with pytest.raises(TicketAccessError, match="Multiple"):
        await e.ops.refresh_panel(e.guild)
    e.channel.send.assert_not_awaited()


@pytest.mark.parametrize("hidden", [False, True])
async def test_panel_unadopted_compact_disabled_panel_blocks_republication(
    panel_env: SimpleNamespace,
    hidden: bool,
) -> None:
    e = panel_env
    if hidden:
        embed, view = await e.ops._render_panel(e.guild, "00112233445546778899aabbccddeeff")
        await e.channel.send(embed=embed, view=view)
    else:
        compact = discord.Embed(title="Support tickets").set_footer(
            text="Panel: ABEiM0RVRneImaq7zN3u_w"
        )
        await e.channel.send(embed=compact)
    e.channel.send.reset_mock()
    with pytest.raises(TicketAccessError, match="Existing panels"):
        await e.ops.refresh_panel(e.guild)
    e.channel.send.assert_not_awaited()


@pytest.mark.parametrize(
    ("legacy", "compact"),
    [
        ("marwie:ticket-header:v2:00112233445546778899aabbccddeeff", "Ref: ABEiM0RVRneImaq7zN3u_w"),
        (
            "marwie:ticket-export:v2:00112233445546778899aabbccddeeff:1",
            "Ref: ABEiM0RVRneImaq7zN3u_w/1",
        ),
    ],
)
def test_compact_ticket_references_preserve_exact_legacy_identity(
    legacy: str, compact: str
) -> None:
    from marwie_bot.features.tickets.operations import message_marker

    message = MagicMock(spec=discord.Message)
    message.embeds = [discord.Embed().set_footer(text=legacy)]
    assert message_marker(message, legacy)
    message.embeds = [discord.Embed().set_footer(text=compact)]
    assert message_marker(message, legacy)
    assert not message_marker(message, legacy.replace("001122", "ff1122"))
    if legacy.endswith(":1"):
        assert not message_marker(message, legacy[:-1] + "2")
        assert not message_marker(message, legacy.replace("ticket-export", "ticket-header"))


async def test_member_ticket_panel_and_forms_have_concise_copy(panel_env: SimpleNamespace) -> None:
    from marwie_bot.features.tickets.views import (
        StaffCloseModal,
        StaffContinueView,
        TicketIntakeModal,
    )

    e = panel_env
    await e.repo.upsert_type(1, "general", "Helpdesk", "Questions for staff.")
    assert e.ops.panel_view is not None
    embed, view = await e.ops._render_panel(e.guild, "00112233445546778899aabbccddeeff")
    assert embed.title == "Support tickets"
    assert embed.description == (
        "Open a private ticket. Support staff and server administrators can read it."
    )
    assert embed.footer.text is None
    assert view is not None
    assert view.children[0].item.placeholder == "Choose a topic"
    assert view.children[0].item.options[0].label == "Helpdesk"
    modal = TicketIntakeModal(20, 1, 10, 100, "general", AsyncMock())
    assert modal.title == "Open a ticket"
    assert modal.subject.placeholder == "What do you need help with?"
    assert modal.description.placeholder == "Include relevant details, steps, or links."
    assert modal.subject.required
    assert modal.description.required
    close = StaffCloseModal(21, 1, 200, 300, 1, AsyncMock())
    assert close.title == "Close ticket"
    assert not close.reason.required
    assert close.reason.placeholder == "Optional reason for closing."
    assert getattr(StaffContinueView(close).children[0], "label", None) == "Continue"
    e.ops.features.get.return_value.enabled = False
    embed, view = await e.ops._render_panel(e.guild, "00112233445546778899aabbccddeeff")
    assert embed.description == "Contact staff for help."
    assert embed.footer.text is None
    assert view is not None
    assert all(
        getattr(item, "disabled", False) or getattr(getattr(item, "item", None), "disabled", False)
        for item in view.children
    )


async def test_member_copy_keeps_technical_errors_out_of_intake(
    panel_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    from marwie_bot.features.tickets.cog import TicketsCog

    e = panel_env
    bot = MagicMock()
    bot.settings.cutover_read_only = False
    cog = TicketsCog(bot, e.ops.tickets, e.resources, e.ops.features, e.ops)
    interaction = MagicMock(spec=discord.Interaction)
    interaction.guild = e.guild
    interaction.guild_id = 1
    interaction.channel_id = 10
    interaction.message.id = 999
    interaction.user.id = 20
    interaction.response.defer = AsyncMock()
    interaction.response.send_message = AsyncMock()
    interaction.followup.send = AsyncMock()
    await cog.select_topic(interaction, "general")
    assert (
        interaction.response.send_message.call_args.args[0]
        == "This panel is outdated. Use the latest ticket panel."
    )
    error = TicketAccessError("The transcript destination conflicts with another channel mapping.")
    monkeypatch.setattr(e.ops, "open_ticket", AsyncMock(side_effect=error))
    await cog.submit_intake(interaction, 10, 999, "general", "Subject", "Details")
    assert (
        interaction.followup.send.call_args.args[0]
        == "Tickets are temporarily unavailable. Contact staff."
    )
    assert str(error) == "The transcript destination conflicts with another channel mapping."


async def test_legacy_header_refreshes_to_compact_reference(staff_env: SimpleNamespace) -> None:
    from marwie_bot.features.tickets.operations import message_marker

    e = staff_env
    reply = await e.ops.staff_action(e.guild, 21, 200, 300, "claim")
    assert reply == "Claimed by <@21>."
    embed = e.header.edit.call_args.kwargs["embed"]
    assert embed.footer.text is None
    assert any(
        field.name == "Status" and field.value == "Claimed by <@21>" for field in embed.fields
    )
    e.header.embeds = [embed]
    assert message_marker(e.header, "marwie:ticket-header:v2:" + e.record.operation_marker)
    reply = await e.ops.staff_action(e.guild, 21, 200, 300, "close")
    assert reply == "Ticket closed. Keep this channel until the transcript is verified."
    embed = e.header.edit.call_args.kwargs["embed"]
    assert any(
        field.name == "Transcript" and field.value == "Pending. Keep this channel."
        for field in embed.fields
    )


@pytest.mark.parametrize("complete", [True, False])
async def test_transcript_copy_and_reference_round_trip(
    staff_env: SimpleNamespace, complete: bool
) -> None:
    from marwie_bot.features.tickets.operations import message_marker

    e = staff_env
    _logs, sent = await prepare_export(e)
    e.ops.message_content = complete
    reply = await e.ops.process_export(e.guild, e.record.id)
    export = (await e.repo.exports_for_ticket(1, e.record.id))[-1]
    assert export.status == "delivered"
    assert export.coverage == ("complete" if complete else "incomplete")
    assert sent
    for i, msg in enumerate(sent.values(), 1):
        assert isinstance(msg, SimpleNamespace)
        embed = msg.embeds[0]
        assert embed.title == f"Ticket #{e.record.id} · Transcript {i}/{len(sent)}"
        assert embed.footer.text.startswith("Ref: ")
        assert message_marker(
            cast(discord.Message, msg), f"marwie:ticket-export:v2:{export.marker}:{i}"
        )
    header = e.header.edit.call_args.kwargs["embed"]
    label = next(field.value for field in header.fields if field.name == "Transcript")
    if complete:
        assert "Transcript saved" in reply
        assert label.startswith(f"Saved · Export #{export.id}")
        assert "save attachments" in label
    else:
        assert "incomplete" in reply
        assert "Keep the ticket channel." in reply
        assert label == f"Incomplete · Export #{export.id}. Keep this channel."


async def test_topic_cleanup_failure_preserves_private_marker(staff_env: SimpleNamespace) -> None:
    e = staff_env
    original = e.channel.edit.side_effect

    async def edit(**kwargs: object) -> MagicMock:
        if "topic" in kwargs:
            raise discord.Forbidden(MagicMock(status=403, reason="Forbidden"), "cannot edit topic")
        return cast(MagicMock, await original(**kwargs))

    e.channel.edit.side_effect = edit
    reply = await e.ops.staff_action(e.guild, 21, 200, 300, "claim")
    assert reply == "Claimed by <@21>."
    assert e.channel.topic == "marwie:ticket:v2:" + e.record.operation_marker
    assert e.header.embeds[0].footer.text is None
    assert (await e.repo.get(1, e.record.id)).status == "claimed"

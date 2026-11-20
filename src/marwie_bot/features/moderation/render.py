from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

import discord

from marwie_bot.db.types import ensure_utc
from marwie_bot.features.moderation.service import ModerationCaseRecord
from marwie_bot.shared.formatting import (
    DISCORD_DESCRIPTION_LIMIT,
    DISCORD_EMBED_TOTAL_LIMIT,
    DISCORD_FIELD_NAME_LIMIT,
    DISCORD_FIELD_VALUE_LIMIT,
    DISCORD_FOOTER_LIMIT,
    DISCORD_MAX_FIELDS,
    DISCORD_TITLE_LIMIT,
    discord_timestamp,
    truncate_text,
)

_EmbedField = tuple[str, str, bool]


def _build_safe_embed(
    *,
    title: str,
    description: str | None = None,
    fields: Sequence[_EmbedField] = (),
    footer: str | None = None,
    timestamp: datetime | None = None,
) -> discord.Embed:
    safe_title = truncate_text(title, DISCORD_TITLE_LIMIT)
    safe_description = (
        truncate_text(description, DISCORD_DESCRIPTION_LIMIT) if description is not None else None
    )
    safe_footer = truncate_text(footer, DISCORD_FOOTER_LIMIT) if footer is not None else None
    safe_fields: list[_EmbedField] = [
        (
            truncate_text(name, DISCORD_FIELD_NAME_LIMIT),
            truncate_text(value, DISCORD_FIELD_VALUE_LIMIT),
            inline,
        )
        for name, value, inline in fields[:DISCORD_MAX_FIELDS]
    ]

    def _total_chars() -> int:
        return (
            len(safe_title)
            + (len(safe_description) if safe_description is not None else 0)
            + (len(safe_footer) if safe_footer is not None else 0)
            + sum(len(name) + len(value) for name, value, _ in safe_fields)
        )

    overage = _total_chars() - DISCORD_EMBED_TOTAL_LIMIT
    if overage > 0 and safe_description:
        keep = max(0, len(safe_description) - overage)
        safe_description = truncate_text(safe_description, keep)
        overage = _total_chars() - DISCORD_EMBED_TOTAL_LIMIT

    if overage > 0 and safe_footer:
        keep = max(0, len(safe_footer) - overage)
        safe_footer = truncate_text(safe_footer, keep)
        overage = _total_chars() - DISCORD_EMBED_TOTAL_LIMIT

    if overage > 0:
        for idx in range(len(safe_fields) - 1, -1, -1):
            if overage <= 0:
                break
            name, value, inline = safe_fields[idx]
            reduce_by = min(len(value), overage)
            safe_fields[idx] = (name, truncate_text(value, len(value) - reduce_by), inline)
            overage = _total_chars() - DISCORD_EMBED_TOTAL_LIMIT

    embed = discord.Embed(
        title=safe_title,
        description=safe_description,
        color=discord.Color.orange(),
        timestamp=timestamp,
    )
    for name, value, inline in safe_fields:
        embed.add_field(name=name, value=value, inline=inline)
    if safe_footer:
        embed.set_footer(text=safe_footer)
    return embed


def _format_history_case_field(
    case: ModerationCaseRecord,
    *,
    max_value_chars: int,
) -> _EmbedField:
    name = truncate_text(f"Case #{case.id} | {case.action}", DISCORD_FIELD_NAME_LIMIT)
    prefix = f"**Moderator:** <@{case.moderator_id}>\n**Reason:** "
    expiry = (
        f"\n**Expires:** {discord_timestamp(case.expires_at, 'R')}"
        if case.expires_at is not None
        else ""
    )
    suffix = f"\n**When:** {discord_timestamp(case.created_at, 'R')}{expiry}"
    reason_budget = max(0, max_value_chars - len(prefix) - len(suffix))
    safe_reason = truncate_text(case.reason, reason_budget)
    value = truncate_text(f"{prefix}{safe_reason}{suffix}", max_value_chars)
    return (name, value, False)


def render_moderation_history_page(
    member_name: str,
    cases: Sequence[ModerationCaseRecord],
    *,
    page_index: int,
    total_pages: int,
    total_cases: int,
) -> discord.Embed:
    """Render one page of a member's moderation history within Discord embed limits."""
    title = truncate_text(f"Moderation history: {member_name}", DISCORD_TITLE_LIMIT)
    footer = truncate_text(
        f"Page {page_index + 1} of {total_pages} ({total_cases} total)",
        DISCORD_FOOTER_LIMIT,
    )
    if not cases:
        return _build_safe_embed(
            title=title,
            description="No moderation cases found.",
            footer=footer,
        )

    visible_cases = cases[:DISCORD_MAX_FIELDS]
    field_name_chars = sum(
        len(truncate_text(f"Case #{case.id} | {case.action}", DISCORD_FIELD_NAME_LIMIT))
        for case in visible_cases
    )
    available_value_chars = max(
        0,
        DISCORD_EMBED_TOTAL_LIMIT - len(title) - len(footer) - field_name_chars,
    )
    per_field_budget = min(DISCORD_FIELD_VALUE_LIMIT, available_value_chars // len(visible_cases))
    fields = [
        _format_history_case_field(case, max_value_chars=per_field_budget) for case in visible_cases
    ]
    return _build_safe_embed(title=title, fields=fields, footer=footer)


def render_moderation_audit_embed(case: ModerationCaseRecord) -> discord.Embed:
    """Render a moderation audit log embed for a recorded case."""
    fields: list[_EmbedField] = [
        ("Action", case.action, True),
        ("Target", f"<@{case.target_id}>", True),
        ("Moderator", f"<@{case.moderator_id}>", True),
        ("Reason", truncate_text(case.reason, DISCORD_FIELD_VALUE_LIMIT), False),
    ]
    if case.expires_at is not None:
        fields.append(("Expires", discord_timestamp(case.expires_at, "R"), False))
    return _build_safe_embed(
        title=f"Moderation case #{case.id}",
        fields=fields,
        timestamp=ensure_utc(case.created_at),
    )


def render_moderation_dm_embed(guild_name: str, case: ModerationCaseRecord) -> discord.Embed:
    """Render a member DM notice embed for a moderation action."""
    title = truncate_text(f"Moderation action: {case.action}", DISCORD_TITLE_LIMIT)
    footer = truncate_text(f"Case #{case.id}", DISCORD_FOOTER_LIMIT) if case.id else None
    prefix = f"**Server:** {guild_name}\n**Reason:** "
    suffix = (
        f"\n**Expires:** {discord_timestamp(case.expires_at, 'R')}"
        if case.expires_at is not None
        else ""
    )
    max_desc = min(
        DISCORD_DESCRIPTION_LIMIT,
        DISCORD_EMBED_TOTAL_LIMIT - len(title) - (len(footer) if footer is not None else 0),
    )
    reason_budget = max(0, max_desc - len(prefix) - len(suffix))
    safe_reason = truncate_text(case.reason, reason_budget)
    description = f"{prefix}{safe_reason}{suffix}"
    return _build_safe_embed(title=title, description=description, footer=footer)

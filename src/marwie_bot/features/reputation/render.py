from __future__ import annotations

from collections.abc import Sequence

import discord

from marwie_bot.features.analytics.models import RatioValue
from marwie_bot.features.configuration.schemas import ReputationThresholds
from marwie_bot.features.reputation.service import RankedEntry, ReputationProfile
from marwie_bot.shared.formatting import (
    DISCORD_DESCRIPTION_LIMIT,
    DISCORD_EMBED_TOTAL_LIMIT,
    DISCORD_FIELD_NAME_LIMIT,
    DISCORD_FIELD_VALUE_LIMIT,
    DISCORD_FOOTER_LIMIT,
    DISCORD_MAX_FIELDS,
    DISCORD_TITLE_LIMIT,
    format_ratio,
    truncate_text,
)

_EmbedField = tuple[str, str, bool]
_PROGRESS_BAR_WIDTH = 10


def _progress_bar(current: int, total: int, *, width: int = _PROGRESS_BAR_WIDTH) -> str:
    if total <= 0:
        filled = width
    else:
        ratio = max(0.0, min(1.0, current / total))
        filled = round(ratio * width)
    return ("█" * filled) + ("░" * (width - filled))


def _resolve_tier_and_progress(points: int, thresholds: ReputationThresholds) -> tuple[str, str]:
    if points >= thresholds.mentor:
        return "Mentor", "Mentor (max tier reached)"

    if points >= thresholds.contributor:
        tier = "Contributor"
        prev_threshold = thresholds.contributor
        next_tier = "Mentor"
        next_threshold = thresholds.mentor
    elif points >= thresholds.builder:
        tier = "Builder"
        prev_threshold = thresholds.builder
        next_tier = "Contributor"
        next_threshold = thresholds.contributor
    else:
        tier = "Member"
        prev_threshold = 0
        next_tier = "Builder"
        next_threshold = thresholds.builder

    bar = _progress_bar(points - prev_threshold, next_threshold - prev_threshold)
    remaining = max(0, next_threshold - points)
    return tier, f"{bar} {remaining} points to {next_tier} ({next_threshold})"


def _build_safe_embed(
    *,
    title: str,
    description: str | None = None,
    fields: Sequence[_EmbedField] = (),
    footer: str | None = None,
    color: discord.Color | None = None,
) -> discord.Embed:
    resolved_color = color if color is not None else discord.Color.blurple()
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
        color=resolved_color,
    )
    for name, value, inline in safe_fields:
        embed.add_field(name=name, value=value, inline=inline)
    if safe_footer:
        embed.set_footer(text=safe_footer)
    return embed


def render_rank_embed(
    member_mention: str,
    profile: ReputationProfile,
    thresholds: ReputationThresholds,
) -> discord.Embed:
    """Render a compact reputation rank embed with tier progress."""
    tier, progress_text = _resolve_tier_and_progress(profile.points, thresholds)
    fields: list[_EmbedField] = [
        ("Member", member_mention, True),
        ("Tier", tier, True),
        ("Rank", f"#{profile.rank}", True),
        ("Points", str(profile.points), True),
        ("Next-tier progress", progress_text, False),
    ]
    return _build_safe_embed(title="Reputation rank", fields=fields)


def render_profile_embed(
    member_mention: str,
    profile: ReputationProfile,
    thresholds: ReputationThresholds,
    *,
    quiz_correct: int = 0,
    quiz_total: int = 0,
) -> discord.Embed:
    """Render a community profile embed with activity breakdown and quiz accuracy."""
    tier, progress_text = _resolve_tier_and_progress(profile.points, thresholds)
    activity_text = (
        "\n".join(f"`{kind}`: {count}" for kind, count in sorted(profile.event_counts.items()))
        or "No reputation events yet."
    )
    quiz_text = format_ratio(RatioValue(numerator=quiz_correct, denominator=quiz_total))
    fields: list[_EmbedField] = [
        ("Member", member_mention, True),
        ("Tier", tier, True),
        ("Rank", f"#{profile.rank}", True),
        ("Points", str(profile.points), True),
        ("Tier progress", progress_text, False),
        ("Quiz accuracy", quiz_text, True),
        ("Activity breakdown", activity_text, False),
    ]
    return _build_safe_embed(title="Community profile", fields=fields)


def render_leaderboard_pages(
    entries: Sequence[RankedEntry],
    *,
    page_size: int = 10,
) -> list[discord.Embed]:
    """Render paginated leaderboard embeds using precomputed competition ranks."""
    if page_size < 1:
        raise ValueError("page_size must be at least 1.")

    if not entries:
        return [
            _build_safe_embed(
                title="Reputation leaderboard",
                description="No reputation data yet.",
                footer="Page 1 of 1 (0 ranked)",
            )
        ]

    total_entries = len(entries)
    total_pages = (total_entries + page_size - 1) // page_size
    pages: list[discord.Embed] = []
    for page_index in range(total_pages):
        start = page_index * page_size
        chunk = entries[start : start + page_size]
        lines = [f"**#{entry.rank}** <@{entry.user_id}> - {entry.points} points" for entry in chunk]
        pages.append(
            _build_safe_embed(
                title="Reputation leaderboard",
                description="\n".join(lines),
                footer=f"Page {page_index + 1} of {total_pages} ({total_entries} ranked)",
            )
        )
    return pages

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import discord

from marwie_bot.config.resources import FeatureName, ResourceKey
from marwie_bot.features.configuration.schemas import (
    AnalyticsFeatureConfig,
    AnonymousQuestionsConfig,
    MessageLogsConfig,
    QuizFeatureConfig,
    ReputationConfig,
    ReputationThresholds,
)
from marwie_bot.features.configuration.service import FeatureConfigRecord
from marwie_bot.shared.formatting import (
    DISCORD_DESCRIPTION_LIMIT,
    DISCORD_EMBED_TOTAL_LIMIT,
    DISCORD_FOOTER_LIMIT,
    DISCORD_TITLE_LIMIT,
    truncate_text,
)


@dataclass(frozen=True, slots=True)
class ResourceStatusItem:
    key: ResourceKey
    label: str
    stale: bool


def _pluralize(count: int, noun: str) -> str:
    suffix = "" if count == 1 else "s"
    return f"{count} {noun}{suffix}"


def _build_safe_embed(
    *,
    title: str,
    description: str,
    footer: str,
) -> discord.Embed:
    safe_title = truncate_text(title, DISCORD_TITLE_LIMIT)
    safe_footer = truncate_text(footer, DISCORD_FOOTER_LIMIT)
    desc_budget = min(
        DISCORD_DESCRIPTION_LIMIT,
        max(0, DISCORD_EMBED_TOTAL_LIMIT - len(safe_title) - len(safe_footer)),
    )
    safe_description = truncate_text(description, desc_budget)
    embed = discord.Embed(
        title=safe_title,
        description=safe_description,
        color=discord.Color.blurple(),
    )
    if safe_footer:
        embed.set_footer(text=safe_footer)
    return embed


def _format_resource_line(item: ResourceStatusItem) -> str:
    label = item.label
    if item.stale and "(stale)" not in label:
        label = f"{label} (stale)"
    return f"`{item.key.value}`: {label}"


def _summarize_feature_config(feature: FeatureName, config: dict[str, Any]) -> str | None:
    try:
        if feature is FeatureName.REPUTATION:
            reputation = ReputationConfig.from_config(config)
            if reputation.thresholds != ReputationThresholds():
                t = reputation.thresholds
                return f"thresholds: {t.builder}/{t.contributor}/{t.mentor}"
            return None

        if feature is FeatureName.QUIZZES:
            quizzes = QuizFeatureConfig.from_config(config)
            if quizzes.interval_hours is not None:
                return f"interval: every {quizzes.interval_hours}h"
            return None

        if feature is FeatureName.MESSAGE_LOGS:
            message_logs = MessageLogsConfig.from_config(config)
            if message_logs.ignored_channel_ids:
                return _pluralize(len(message_logs.ignored_channel_ids), "ignored channel")
            return None

        if feature is FeatureName.ANONYMOUS_QUESTIONS:
            anon_questions = AnonymousQuestionsConfig.from_config(config)
            if anon_questions != AnonymousQuestionsConfig():
                return (
                    f"limit: {anon_questions.daily_limit}/day, "
                    f"cooldown: {anon_questions.cooldown_minutes}m"
                )
            return None

        if feature is FeatureName.ANALYTICS:
            analytics = AnalyticsFeatureConfig.from_config(config)
            parts: list[str] = []
            if analytics.passive_enabled:
                allowed_count = len(analytics.allowed_channel_ids)
                parts.append(
                    f"passive telemetry: enabled "
                    f"({analytics.allowlist_mode}, {allowed_count} allowlisted)"
                )
            else:
                parts.append("passive telemetry: disabled")
            if analytics.excluded_channel_ids:
                parts.append(_pluralize(len(analytics.excluded_channel_ids), "excluded channel"))
            if analytics.report_cadence_hours != 168:
                parts.append(f"cadence: {analytics.report_cadence_hours}h")
            return "; ".join(parts)
    except ValueError:
        return "invalid config"

    return None


def _render_resources_page(resources: Sequence[ResourceStatusItem]) -> discord.Embed:
    stale_count = sum(1 for item in resources if item.stale)
    footer = (
        f"Page 1 of 2 (Resources | {stale_count} stale)"
        if stale_count > 0
        else "Page 1 of 2 (Resources)"
    )
    if not resources:
        description = "No Discord resources configured yet."
    else:
        description = "\n".join(_format_resource_line(item) for item in resources)
    return _build_safe_embed(
        title="Bot setup: Discord resources",
        description=description,
        footer=footer,
    )


def _render_features_page(features: Sequence[FeatureConfigRecord]) -> discord.Embed:
    by_feature = {record.feature: record for record in features}
    lines: list[str] = []
    for feature in FeatureName:
        record = by_feature.get(feature)
        enabled = True if record is None else record.enabled
        config = {} if record is None else record.config
        state = "enabled" if enabled else "disabled"
        summary = _summarize_feature_config(feature, config)
        if summary:
            lines.append(f"`{feature.value}`: **{state}** - {summary}")
        else:
            lines.append(f"`{feature.value}`: **{state}**")
    return _build_safe_embed(
        title="Bot setup: Features and settings",
        description="\n".join(lines),
        footer="Page 2 of 2 (Features and settings)",
    )


def render_setup_status_pages(
    resources: Sequence[ResourceStatusItem],
    features: Sequence[FeatureConfigRecord],
) -> list[discord.Embed]:
    """Render the 2-page setup status embeds for Discord resources and feature settings."""
    return [
        _render_resources_page(resources),
        _render_features_page(features),
    ]

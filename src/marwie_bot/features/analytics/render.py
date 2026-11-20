from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Literal

import discord

from marwie_bot.db.types import ensure_utc
from marwie_bot.features.analytics.models import CoverageSummary, RangeReport
from marwie_bot.shared.formatting import (
    DISCORD_DESCRIPTION_LIMIT,
    DISCORD_EMBED_TOTAL_LIMIT,
    DISCORD_FIELD_NAME_LIMIT,
    DISCORD_FIELD_VALUE_LIMIT,
    DISCORD_FOOTER_LIMIT,
    DISCORD_MAX_FIELDS,
    DISCORD_TITLE_LIMIT,
    discord_timestamp,
    format_duration,
    format_ratio,
    render_sparkline,
    truncate_text,
)

AnalyticsCategory = Literal["overview", "operations", "community", "activity"]

_COVERAGE_ORDER = ("business_events", "messages", "voice")
_FAMILY_LABELS: dict[str, str] = {
    "business_events": "Business events",
    "messages": "Messages",
    "voice": "Voice",
}
_NOTE_PREVIEW_LIMIT = 160

_EmbedField = tuple[str, str, bool]


def _format_optional_count(value: int | None) -> str:
    return "Not enabled" if value is None else str(value)


def _format_window_description(report: RangeReport) -> str:
    start_ts = discord_timestamp(report.period_start, "f")
    end_ts = discord_timestamp(report.period_end, "f")
    return f"Window: {start_ts} to {end_ts} ({report.bucket_granularity} buckets)"


def _ordered_coverage_items(report: RangeReport) -> list[tuple[str, CoverageSummary]]:
    items: list[tuple[str, CoverageSummary]] = []
    seen: set[str] = set()
    for family in _COVERAGE_ORDER:
        if family in report.coverage:
            items.append((family, report.coverage[family]))
            seen.add(family)
    for family, summary in report.coverage.items():
        if family not in seen:
            items.append((family, summary))
    return items


def _format_coverage_entry(family: str, summary: CoverageSummary) -> str:
    label = _FAMILY_LABELS.get(family, family.replace("_", " ").capitalize())
    note = truncate_text(summary.note, _NOTE_PREVIEW_LIMIT) if summary.note else None
    if summary.status == "complete":
        return f"{label}: complete"
    if summary.status == "partial":
        details = (
            f"{summary.covered_ratio:.0%} covered, "
            f"{summary.gap_count} gap(s), "
            f"{summary.dropped_events} dropped"
        )
        if note:
            details = f"{details}; {note}"
        return f"{label}: partial ({details})"
    if note:
        return f"{label}: unavailable ({note})"
    return f"{label}: unavailable"


def _build_coverage_footer(report: RangeReport) -> str | None:
    incomplete = [
        _format_coverage_entry(family, summary)
        for family, summary in _ordered_coverage_items(report)
        if summary.status != "complete"
    ]
    if not incomplete:
        return None
    return f"Coverage notice: {'; '.join(incomplete)}"


def _build_embed(
    *,
    title: str,
    description: str,
    fields: Sequence[_EmbedField],
    footer: str,
    report: RangeReport,
    color: discord.Color | None = None,
) -> discord.Embed:
    resolved_color = color if color is not None else discord.Color.blurple()
    safe_title = truncate_text(title, DISCORD_TITLE_LIMIT)
    safe_description = truncate_text(description, DISCORD_DESCRIPTION_LIMIT)
    safe_footer = truncate_text(footer, DISCORD_FOOTER_LIMIT)
    safe_fields: list[tuple[str, str, bool]] = [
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
            + len(safe_description)
            + len(safe_footer)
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
        timestamp=ensure_utc(report.generated_at),
    )
    for name, value, inline in safe_fields:
        embed.add_field(name=name, value=value, inline=inline)
    if safe_footer:
        embed.set_footer(text=safe_footer)
    return embed


def _overview_fields(report: RangeReport) -> list[_EmbedField]:
    totals = report.totals
    operations_lines = [
        f"Moderation cases: {totals.moderation_cases}",
        (
            f"Tickets: {totals.tickets_opened} opened, "
            f"{totals.tickets_closed} closed ({report.tickets_closed_distinct} distinct), "
            f"{totals.tickets_reopened} reopened"
        ),
        (
            f"Open backlog: {report.open_ticket_backlog} | "
            f"Median close time: {format_duration(report.ticket_median_close_seconds)}"
        ),
    ]
    community_lines = [
        f"Quizzes: {totals.quiz_answers} answers ({format_ratio(report.quiz_accuracy)})",
        f"Reputation events: {totals.reputation_events}",
        (
            f"Published anonymous: {totals.anonymous_questions} questions, "
            f"{totals.anonymous_messages} messages"
        ),
    ]
    activity_lines = [
        f"Human messages: {_format_optional_count(totals.human_messages)}",
        f"Voice member minutes: {_format_optional_count(totals.voice_member_minutes)}",
    ]
    return [
        ("Operations", "\n".join(operations_lines), False),
        ("Community", "\n".join(community_lines), False),
        ("Activity pulse", "\n".join(activity_lines), False),
    ]


def _operations_fields(report: RangeReport) -> list[_EmbedField]:
    totals = report.totals
    trend_lines = [
        f"Moderation: `{render_sparkline([b.moderation_cases for b in report.series])}`",
        f"Tickets opened: `{render_sparkline([b.tickets_opened for b in report.series])}`",
        f"Tickets closed: `{render_sparkline([b.tickets_closed for b in report.series])}`",
        f"Tickets reopened: `{render_sparkline([b.tickets_reopened for b in report.series])}`",
    ]
    return [
        ("Moderation cases", str(totals.moderation_cases), True),
        ("Tickets opened", str(totals.tickets_opened), True),
        (
            "Tickets closed",
            f"{totals.tickets_closed} total ({report.tickets_closed_distinct} distinct)",
            True,
        ),
        ("Tickets reopened", str(totals.tickets_reopened), True),
        ("Open ticket backlog", str(report.open_ticket_backlog), True),
        ("Median close time", format_duration(report.ticket_median_close_seconds), True),
        ("Trends", "\n".join(trend_lines), False),
    ]


def _community_fields(report: RangeReport) -> list[_EmbedField]:
    totals = report.totals
    trend_lines = [
        f"Quiz answers: `{render_sparkline([b.quiz_answers for b in report.series])}`",
        f"Reputation events: `{render_sparkline([b.reputation_events for b in report.series])}`",
        f"Anonymous questions: `{render_sparkline([b.anonymous_questions for b in report.series])}`",
        f"Anonymous messages: `{render_sparkline([b.anonymous_messages for b in report.series])}`",
    ]
    return [
        ("Quiz answers", str(totals.quiz_answers), True),
        ("Quiz accuracy", format_ratio(report.quiz_accuracy), True),
        ("Reputation events", str(totals.reputation_events), True),
        ("Anonymous questions (published)", str(totals.anonymous_questions), True),
        ("Anonymous messages (published)", str(totals.anonymous_messages), True),
        ("Trends", "\n".join(trend_lines), False),
    ]


def _activity_fields(report: RangeReport) -> list[_EmbedField]:
    totals = report.totals
    trend_lines = [
        f"Human messages: `{render_sparkline([b.human_messages for b in report.series])}`",
        f"Voice minutes: `{render_sparkline([b.voice_member_minutes for b in report.series])}`",
    ]
    coverage_lines = [
        _format_coverage_entry(family, summary)
        for family, summary in _ordered_coverage_items(report)
    ]
    return [
        ("Human messages", _format_optional_count(totals.human_messages), True),
        ("Voice member minutes", _format_optional_count(totals.voice_member_minutes), True),
        ("Trends", "\n".join(trend_lines), False),
        (
            "Coverage",
            "\n".join(coverage_lines) if coverage_lines else "No coverage metadata",
            False,
        ),
    ]


_CATEGORY_SPECS: dict[AnalyticsCategory, tuple[str, Callable[[RangeReport], list[_EmbedField]]]] = {
    "overview": ("Analytics overview", _overview_fields),
    "operations": ("Operations analytics", _operations_fields),
    "community": ("Community analytics", _community_fields),
    "activity": ("Activity analytics", _activity_fields),
}


def render_weekly_analytics_embed(report: RangeReport) -> discord.Embed:
    """Render the 7-day weekly community operations summary embed from a RangeReport."""
    totals = report.totals
    fields: list[_EmbedField] = [
        ("Moderation cases", str(totals.moderation_cases), True),
        ("Tickets opened", str(totals.tickets_opened), True),
        (
            "Tickets closed",
            f"{totals.tickets_closed} ({report.tickets_closed_distinct} distinct)",
            True,
        ),
        ("Tickets reopened", str(totals.tickets_reopened), True),
        ("Open ticket backlog", str(report.open_ticket_backlog), True),
        ("Median ticket close time", format_duration(report.ticket_median_close_seconds), True),
        ("Quiz answers", str(totals.quiz_answers), True),
        ("Quiz accuracy", format_ratio(report.quiz_accuracy), True),
        ("Anonymous questions (published)", str(totals.anonymous_questions), True),
        ("Anonymous messages (published)", str(totals.anonymous_messages), True),
        ("Reputation events", str(totals.reputation_events), True),
    ]
    coverage_footer = _build_coverage_footer(report)
    footer = coverage_footer or "Aggregate activity from the previous 7 days"
    return _build_embed(
        title="Weekly community operations",
        description=_format_window_description(report),
        fields=fields,
        footer=footer,
        report=report,
    )


def render_analytics_embed(
    report: RangeReport,
    *,
    category: AnalyticsCategory = "overview",
) -> discord.Embed:
    """Render a category-specific analytics embed for the given RangeReport."""
    spec = _CATEGORY_SPECS.get(category)
    if spec is None:
        raise ValueError(f"Unsupported analytics category: {category!r}")
    heading, field_builder = spec
    coverage_footer = _build_coverage_footer(report)
    footer = coverage_footer or f"Range: {report.range_key} | Coverage: complete"
    return _build_embed(
        title=f"{heading} ({report.range_key})",
        description=_format_window_description(report),
        fields=field_builder(report),
        footer=footer,
        report=report,
    )

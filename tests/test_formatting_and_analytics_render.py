from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from marwie_bot.features.analytics.models import (
    CoverageSummary,
    MetricBucket,
    RangeKey,
    RangeReport,
    RatioValue,
)
from marwie_bot.features.analytics.render import (
    render_analytics_embed,
    render_weekly_analytics_embed,
)
from marwie_bot.shared.formatting import (
    DISCORD_DESCRIPTION_LIMIT,
    DISCORD_EMBED_TOTAL_LIMIT,
    DISCORD_FIELD_NAME_LIMIT,
    DISCORD_FIELD_VALUE_LIMIT,
    DISCORD_FOOTER_LIMIT,
    DISCORD_MAX_FIELDS,
    DISCORD_TITLE_LIMIT,
    PaginatedEmbedView,
    discord_timestamp,
    format_duration,
    format_ratio,
    render_sparkline,
    truncate_text,
)


def _make_report(
    *,
    range_key: RangeKey = "7d",
    human_messages: int | None = None,
    voice_member_minutes: int | None = None,
    coverage: dict[str, CoverageSummary] | None = None,
    ticket_median_close_seconds: int | None = 5040,
    quiz_correct: int = 3,
    quiz_answers: int = 4,
) -> RangeReport:
    base_start = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
    buckets = tuple(
        MetricBucket(
            period_start=base_start + timedelta(days=idx),
            period_end=base_start + timedelta(days=idx + 1),
            moderation_cases=idx % 2,
            tickets_opened=idx + 1,
            tickets_closed=idx,
            tickets_reopened=1 if idx == 2 else 0,
            quiz_answers=1 if idx < 4 else 0,
            quiz_correct=1 if idx < 3 else 0,
            anonymous_questions=1 if idx % 3 == 0 else 0,
            anonymous_messages=idx,
            reputation_events=idx * 2,
            human_messages=None
            if human_messages is None
            else (0 if human_messages == 0 else idx * 10),
            voice_member_minutes=(
                None
                if voice_member_minutes is None
                else (0 if voice_member_minutes == 0 else idx * 5)
            ),
        )
        for idx in range(7)
    )
    totals = MetricBucket(
        period_start=base_start,
        period_end=base_start + timedelta(days=7),
        moderation_cases=sum(bucket.moderation_cases for bucket in buckets),
        tickets_opened=sum(bucket.tickets_opened for bucket in buckets),
        tickets_closed=sum(bucket.tickets_closed for bucket in buckets),
        tickets_reopened=sum(bucket.tickets_reopened for bucket in buckets),
        quiz_answers=quiz_answers,
        quiz_correct=quiz_correct,
        anonymous_questions=sum(bucket.anonymous_questions for bucket in buckets),
        anonymous_messages=sum(bucket.anonymous_messages for bucket in buckets),
        reputation_events=sum(bucket.reputation_events for bucket in buckets),
        human_messages=human_messages,
        voice_member_minutes=voice_member_minutes,
    )
    default_coverage = {
        "business_events": CoverageSummary(
            status="complete",
            covered_ratio=1.0,
            gap_count=0,
            dropped_events=0,
            note=None,
        ),
        "messages": CoverageSummary(
            status="unavailable",
            covered_ratio=0.0,
            gap_count=0,
            dropped_events=0,
            note="Passive telemetry disabled",
        ),
        "voice": CoverageSummary(
            status="unavailable",
            covered_ratio=0.0,
            gap_count=0,
            dropped_events=0,
            note="Passive telemetry disabled",
        ),
    }
    return RangeReport(
        range_key=range_key,
        bucket_granularity="day",
        period_start=base_start,
        period_end=base_start + timedelta(days=7),
        generated_at=base_start + timedelta(days=7, minutes=5),
        coverage=coverage if coverage is not None else default_coverage,
        totals=totals,
        quiz_accuracy=RatioValue(numerator=quiz_correct, denominator=quiz_answers),
        tickets_closed_distinct=18,
        open_ticket_backlog=4,
        ticket_median_close_seconds=ticket_median_close_seconds,
        series=buckets,
    )


def _make_interaction(*, user_id: int, response_done: bool = False) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=user_id)
    interaction.response = SimpleNamespace(
        is_done=lambda: response_done,
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
    )
    return interaction


def _assert_embed_within_limits(embed: discord.Embed) -> None:
    assert embed.title is None or len(embed.title) <= DISCORD_TITLE_LIMIT
    assert embed.description is None or len(embed.description) <= DISCORD_DESCRIPTION_LIMIT
    assert len(embed.fields) <= DISCORD_MAX_FIELDS
    for field in embed.fields:
        assert field.name is not None
        assert field.value is not None
        assert len(field.name) <= DISCORD_FIELD_NAME_LIMIT
        assert len(field.value) <= DISCORD_FIELD_VALUE_LIMIT
    if embed.footer and embed.footer.text:
        assert len(embed.footer.text) <= DISCORD_FOOTER_LIMIT
    assert len(embed) <= DISCORD_EMBED_TOTAL_LIMIT


def test_truncate_text_edges() -> None:
    assert truncate_text("", 10) == ""
    assert truncate_text("abc", 10) == "abc"
    assert truncate_text("exact", 5) == "exact"
    assert truncate_text("abcdef", 5) == "ab..."
    assert truncate_text("abcdef", 3) == "abc"
    assert truncate_text("abcdef", 1) == "a"
    assert truncate_text("abcdef", 0) == ""
    assert truncate_text("abcdef", -4) == ""


def test_discord_timestamp_handles_styles_naive_and_offset() -> None:
    naive = datetime(2026, 11, 19, 12, 0, 0)  # noqa: DTZ001
    utc_dt = datetime(2026, 11, 19, 12, 0, 0, tzinfo=UTC)
    manila_dt = datetime(2026, 11, 19, 20, 0, 0, tzinfo=timezone(timedelta(hours=8)))
    expected_epoch = int(utc_dt.timestamp())

    assert discord_timestamp(utc_dt) == f"<t:{expected_epoch}:f>"
    assert discord_timestamp(utc_dt, "R") == f"<t:{expected_epoch}:R>"
    assert discord_timestamp(naive) == f"<t:{expected_epoch}:f>"
    assert discord_timestamp(manila_dt, "T") == f"<t:{expected_epoch}:T>"


def test_format_duration_variants() -> None:
    assert format_duration(None) == "Unavailable"
    assert format_duration(-10) == "0s"
    assert format_duration(0) == "0s"
    assert format_duration(45) == "45s"
    assert format_duration(60) == "1m"
    assert format_duration(125) == "2m 5s"
    assert format_duration(3600) == "1h"
    assert format_duration(3660) == "1h 1m"
    assert format_duration(86400) == "1d"
    assert format_duration(90000) == "1d 1h"


def test_format_ratio_variants() -> None:
    assert format_ratio(RatioValue(0, 0)) == "No answers"
    assert format_ratio(RatioValue(0, 0), empty_label="N/A") == "N/A"
    assert format_ratio(RatioValue(3, 4)) == "75% (3/4)"


def test_render_sparkline_variants() -> None:
    assert render_sparkline([]) == "-"
    assert render_sparkline([0, 0, 0]) == "▁▁▁"
    assert render_sparkline([0, 1, 2, 3, 4, 5, 6, 7]) == "▁▂▃▄▅▆▇█"
    assert render_sparkline([0, None, 10]) == "▁·█"
    assert render_sparkline([None, None]) == "··"


async def test_paginated_embed_view_requires_non_empty_pages() -> None:
    with pytest.raises(ValueError, match="pages"):
        PaginatedEmbedView(invoker_id=10, pages=[])


async def test_paginated_embed_view_single_page_disables_navigation() -> None:
    pages = [discord.Embed(title="Page 1")]
    view = PaginatedEmbedView(invoker_id=10, pages=pages)
    assert view.current_embed.title == "Page 1"
    buttons = [child for child in view.children if isinstance(child, discord.ui.Button)]
    assert [button.disabled for button in buttons] == [True, True, True]
    assert buttons[1].label == "Page 1 of 1"


async def test_paginated_embed_view_navigation_bounds_and_invoker_guard() -> None:
    pages = [discord.Embed(title=f"Page {i}") for i in range(1, 4)]
    view = PaginatedEmbedView(invoker_id=100, pages=pages, timeout=120.0)

    outsider = _make_interaction(user_id=999)
    allowed = await view.interaction_check(outsider)
    assert allowed is False
    outsider.response.send_message.assert_awaited_once()
    assert outsider.response.send_message.call_args.kwargs["ephemeral"] is True

    invoker = _make_interaction(user_id=100)
    assert await view.interaction_check(invoker) is True

    next_cb: Any = view.next_button.callback
    prev_cb: Any = view.previous_button.callback

    await next_cb(invoker)
    assert view.current_index == 1
    assert view.current_embed.title == "Page 2"
    assert view.previous_button.disabled is False
    assert view.next_button.disabled is False
    assert view.page_indicator.label == "Page 2 of 3"

    await next_cb(invoker)
    assert view.current_index == 2
    assert view.previous_button.disabled is False
    assert view.next_button.disabled is True
    assert view.page_indicator.label == "Page 3 of 3"

    # Clicking next past the last page clamps cleanly at 2
    await next_cb(invoker)
    assert view.current_index == 2

    await prev_cb(invoker)
    await prev_cb(invoker)
    assert view.current_index == 0
    assert view.previous_button.disabled is True
    assert view.next_button.disabled is False
    assert view.page_indicator.label == "Page 1 of 3"

    # Clicking previous before page 0 clamps cleanly at 0
    await prev_cb(invoker)
    assert view.current_index == 0

    message = MagicMock(spec=discord.Message)
    message.edit = AsyncMock()
    view.message = message
    await view.on_timeout()
    assert all(child.disabled for child in view.children if isinstance(child, discord.ui.Button))
    message.edit.assert_awaited_once_with(view=view)


def test_render_weekly_analytics_embed_content_and_limits() -> None:
    report = _make_report()
    embed = render_weekly_analytics_embed(report)
    _assert_embed_within_limits(embed)

    assert embed.title == "Weekly community operations"
    assert embed.description is not None
    assert "<t:" in embed.description

    field_map = {field.name: field.value for field in embed.fields}
    assert field_map["Moderation cases"] == str(report.totals.moderation_cases)
    assert "75% (3/4)" in (field_map["Quiz accuracy"] or "")
    assert "1h 24m" in (field_map["Median ticket close time"] or "")
    assert embed.footer is not None
    assert embed.footer.text is not None
    assert "unavailable" in embed.footer.text.lower()


@pytest.mark.parametrize("category", ["overview", "operations", "community", "activity"])
def test_render_analytics_embed_all_categories_and_limits(category: Any) -> None:
    report = _make_report()
    embed = render_analytics_embed(report, category=category)
    _assert_embed_within_limits(embed)
    assert embed.footer is not None
    assert embed.footer.text is not None
    assert "unavailable" in embed.footer.text.lower()


def test_render_analytics_embed_rejects_unknown_category() -> None:
    report = _make_report()
    with pytest.raises(ValueError, match="category"):
        render_analytics_embed(report, category="unknown")  # type: ignore[arg-type]


def test_render_analytics_embed_not_enabled_vs_covered_zero() -> None:
    disabled_report = _make_report(human_messages=None, voice_member_minutes=None)
    disabled_activity = render_analytics_embed(disabled_report, category="activity")
    disabled_fields = {field.name: field.value for field in disabled_activity.fields}
    assert disabled_fields["Human messages"] == "Not enabled"
    assert disabled_fields["Voice member minutes"] == "Not enabled"

    disabled_overview = render_analytics_embed(disabled_report, category="overview")
    overview_text = "\n".join(field.value or "" for field in disabled_overview.fields)
    assert "Not enabled" in overview_text

    complete_coverage = {
        "business_events": CoverageSummary("complete", 1.0, 0, 0, None),
        "messages": CoverageSummary("complete", 1.0, 0, 0, None),
        "voice": CoverageSummary("complete", 1.0, 0, 0, None),
    }
    zero_report = _make_report(
        human_messages=0,
        voice_member_minutes=0,
        coverage=complete_coverage,
    )
    zero_activity = render_analytics_embed(zero_report, category="activity")
    zero_fields = {field.name: field.value for field in zero_activity.fields}
    assert zero_fields["Human messages"] == "0"
    assert zero_fields["Voice member minutes"] == "0"


def test_render_analytics_embed_partial_coverage_footer_details_and_length_cap() -> None:
    long_note = "x" * 2500
    partial_coverage = {
        "business_events": CoverageSummary("complete", 1.0, 0, 0, None),
        "messages": CoverageSummary("partial", 0.85, 2, 5, long_note),
        "voice": CoverageSummary("unavailable", 0.0, 0, 0, "Voice disabled"),
    }
    report = _make_report(human_messages=100, voice_member_minutes=None, coverage=partial_coverage)
    embed = render_analytics_embed(report, category="activity")
    _assert_embed_within_limits(embed)
    assert embed.footer is not None
    assert embed.footer.text is not None
    footer_lower = embed.footer.text.lower()
    assert "partial" in footer_lower
    assert "2" in footer_lower
    assert "5" in footer_lower
    assert "unavailable" in footer_lower

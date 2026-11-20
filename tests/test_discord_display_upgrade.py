from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

from marwie_bot.config.resources import FeatureName, ResourceKey, ResourceType
from marwie_bot.db.migrations import upgrade_database
from marwie_bot.db.models import QuizAnswer, QuizQuestion, QuizSession
from marwie_bot.db.session import Database
from marwie_bot.features.analytics.cog import AnalyticsCog
from marwie_bot.features.analytics.models import (
    RANGE_KEYS,
    CoverageSummary,
    MetricBucket,
    RangeKey,
    RangeReport,
    RatioValue,
)
from marwie_bot.features.analytics.render import AnalyticsCategory, render_analytics_embed
from marwie_bot.features.analytics.views import AnalyticsExplorerView
from marwie_bot.features.configuration.cog import ConfigurationCog
from marwie_bot.features.configuration.render import (
    ResourceStatusItem,
    render_setup_status_pages,
)
from marwie_bot.features.configuration.schemas import ReputationThresholds
from marwie_bot.features.configuration.service import FeatureConfigRecord, GuildResourceRecord
from marwie_bot.features.moderation.cog import ModerationCog, ModerationHistoryView
from marwie_bot.features.moderation.render import (
    render_moderation_audit_embed,
    render_moderation_dm_embed,
    render_moderation_history_page,
)
from marwie_bot.features.moderation.repository import SQLAlchemyModerationRepository
from marwie_bot.features.moderation.service import (
    ModerationCaseRecord,
    ModerationHistoryPage,
    ModerationService,
)
from marwie_bot.features.reputation.cog import ReputationCog
from marwie_bot.features.reputation.render import (
    render_leaderboard_pages,
    render_profile_embed,
    render_rank_embed,
)
from marwie_bot.features.reputation.repository import SQLAlchemyReputationRepository
from marwie_bot.features.reputation.service import (
    RankedEntry,
    ReputationProfile,
    ReputationService,
)
from marwie_bot.shared.confirmations import (
    CommandConfirmationView,
    install_command_confirmations,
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
)


def _make_report(
    *,
    range_key: RangeKey = "7d",
    human_messages: int | None = 120,
    voice_member_minutes: int | None = 45,
    coverage: dict[str, CoverageSummary] | None = None,
) -> RangeReport:
    base_start = datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    bucket_days = {"1d": 1, "3d": 3, "7d": 7, "2w": 14, "1m": 30, "all": 12}[range_key]
    buckets = tuple(
        MetricBucket(
            period_start=base_start + timedelta(days=idx),
            period_end=base_start + timedelta(days=idx + 1),
            moderation_cases=idx % 3,
            tickets_opened=idx + 1,
            tickets_closed=idx,
            tickets_reopened=1 if idx % 4 == 0 else 0,
            quiz_answers=2,
            quiz_correct=1,
            anonymous_questions=1 if idx % 2 == 0 else 0,
            anonymous_messages=idx,
            reputation_events=idx * 2,
            human_messages=None if human_messages is None else (10 + idx),
            voice_member_minutes=None if voice_member_minutes is None else (5 + idx),
        )
        for idx in range(bucket_days)
    )
    totals = MetricBucket(
        period_start=base_start,
        period_end=base_start + timedelta(days=bucket_days),
        moderation_cases=sum(b.moderation_cases for b in buckets),
        tickets_opened=sum(b.tickets_opened for b in buckets),
        tickets_closed=sum(b.tickets_closed for b in buckets),
        tickets_reopened=sum(b.tickets_reopened for b in buckets),
        quiz_answers=sum(b.quiz_answers for b in buckets),
        quiz_correct=sum(b.quiz_correct for b in buckets),
        anonymous_questions=sum(b.anonymous_questions for b in buckets),
        anonymous_messages=sum(b.anonymous_messages for b in buckets),
        reputation_events=sum(b.reputation_events for b in buckets),
        human_messages=human_messages,
        voice_member_minutes=voice_member_minutes,
    )
    default_coverage = {
        "business_events": CoverageSummary("complete", 1.0, 0, 0, None),
        "messages": CoverageSummary("complete", 1.0, 0, 0, None),
        "voice": CoverageSummary("complete", 1.0, 0, 0, None),
    }
    return RangeReport(
        range_key=range_key,
        bucket_granularity="day",
        period_start=base_start,
        period_end=base_start + timedelta(days=bucket_days),
        generated_at=base_start + timedelta(days=bucket_days, minutes=1),
        coverage=coverage if coverage is not None else default_coverage,
        totals=totals,
        quiz_accuracy=RatioValue(numerator=totals.quiz_correct, denominator=totals.quiz_answers),
        tickets_closed_distinct=max(0, totals.tickets_closed - 1),
        open_ticket_backlog=3,
        ticket_median_close_seconds=1800,
        series=buckets,
    )


def _make_interaction(
    *,
    user_id: int = 100,
    guild_id: int | None = 1,
    permissions: discord.Permissions | None = None,
    response_done: bool = False,
) -> MagicMock:
    interaction = MagicMock(spec=discord.Interaction)
    interaction.user = SimpleNamespace(id=user_id)
    interaction.guild_id = guild_id
    interaction.permissions = permissions or discord.Permissions(manage_guild=True)
    interaction.app_permissions = discord.Permissions.all()
    interaction.command = SimpleNamespace(qualified_name="analytics")

    sent_message = MagicMock(spec=discord.Message)
    sent_message.edit = AsyncMock()

    done_state = {"done": response_done}

    async def _defer(*_args: Any, **_kwargs: Any) -> None:
        done_state["done"] = True

    async def _send_message(*_args: Any, **_kwargs: Any) -> None:
        done_state["done"] = True

    async def _edit_message(*_args: Any, **_kwargs: Any) -> None:
        done_state["done"] = True

    interaction.response = SimpleNamespace(
        is_done=lambda: done_state["done"],
        defer=AsyncMock(side_effect=_defer),
        send_message=AsyncMock(side_effect=_send_message),
        edit_message=AsyncMock(side_effect=_edit_message),
    )
    interaction.followup = SimpleNamespace(send=AsyncMock(return_value=sent_message))
    interaction.edit_original_response = AsyncMock()
    interaction.original_response = AsyncMock(
        return_value=MagicMock(spec=discord.InteractionMessage)
    )
    interaction.original_response.return_value.edit = AsyncMock()
    return interaction


def _make_client() -> MagicMock:
    client = MagicMock(spec=discord.Client)
    client.http = MagicMock()
    client._connection = MagicMock()
    client._connection._command_tree = None
    return client


def _make_analytics_cog(
    reports_by_range: dict[RangeKey, RangeReport] | None = None,
) -> tuple[AnalyticsCog, MagicMock, list[tuple[str, Any]]]:
    call_log: list[tuple[str, Any]] = []
    reports = reports_by_range or {key: _make_report(range_key=key) for key in RANGE_KEYS}

    analytics = MagicMock()

    async def _range_report(guild_id: int, range_key: RangeKey = "7d") -> RangeReport:
        call_log.append(("range_report", (guild_id, range_key)))
        return reports[range_key]

    analytics.range_report = AsyncMock(side_effect=_range_report)

    bot = MagicMock()
    bot.settings = SimpleNamespace(enable_background_tasks=False, cutover_read_only=True)
    cog = AnalyticsCog(
        bot=bot,
        analytics=analytics,
        resources=MagicMock(),
        features=MagicMock(),
        job_state=MagicMock(),
    )
    return cog, analytics, call_log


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


async def test_analytics_command_confirmation_flow_defers_before_db_and_attaches_view() -> None:
    cog, analytics, call_log = _make_analytics_cog()
    tree = app_commands.CommandTree(_make_client())
    tree.add_command(cog.analytics_command)
    wrapped = install_command_confirmations(tree)
    assert wrapped == 1

    command = tree.get_command("analytics")
    assert isinstance(command, app_commands.Command)

    slash_interaction = _make_interaction(user_id=42, guild_id=777)
    wrapped_cb: Any = command.callback
    await wrapped_cb(cog, slash_interaction, period="1m")

    slash_interaction.response.send_message.assert_awaited_once()
    prompt_text = slash_interaction.response.send_message.call_args.args[0]
    assert "- `period`: `1m`" in prompt_text
    assert "Choice(" not in prompt_text

    confirm_view = slash_interaction.response.send_message.call_args.kwargs["view"]
    assert isinstance(confirm_view, CommandConfirmationView)

    approve_interaction = _make_interaction(user_id=42, guild_id=777)
    original_defer = approve_interaction.response.defer

    async def _recording_defer(*args: Any, **kwargs: Any) -> None:
        call_log.append(("defer", kwargs))
        await original_defer(*args, **kwargs)

    approve_interaction.response.defer = AsyncMock(side_effect=_recording_defer)

    approve_cb: Any = confirm_view.approve.callback
    await approve_cb(approve_interaction)

    assert call_log == [
        ("defer", {"ephemeral": True, "thinking": True}),
        ("range_report", (777, "1m")),
    ]
    analytics.range_report.assert_awaited_once_with(777, "1m")
    approve_interaction.followup.send.assert_awaited_once()
    followup_kwargs = approve_interaction.followup.send.call_args.kwargs
    assert followup_kwargs["ephemeral"] is True
    assert followup_kwargs["wait"] is True
    assert isinstance(followup_kwargs["embed"], discord.Embed)
    assert "(1m)" in (followup_kwargs["embed"].title or "")
    explorer_view = followup_kwargs["view"]
    assert isinstance(explorer_view, AnalyticsExplorerView)
    assert explorer_view.current_range == "1m"
    assert explorer_view.current_category == "overview"
    assert explorer_view.message is approve_interaction.followup.send.return_value


async def test_analytics_command_defaults_to_7d_and_explicit_period() -> None:
    cog, analytics, _ = _make_analytics_cog()
    callback: Any = cog.analytics_command.callback

    default_interaction = _make_interaction(user_id=10, guild_id=55)
    await callback(cog, default_interaction)
    analytics.range_report.assert_awaited_once_with(55, "7d")
    default_view = default_interaction.followup.send.call_args.kwargs["view"]
    assert isinstance(default_view, AnalyticsExplorerView)
    assert default_view.current_range == "7d"

    analytics.range_report.reset_mock()
    explicit_interaction = _make_interaction(user_id=10, guild_id=55)
    await callback(cog, explicit_interaction, period="1m")
    analytics.range_report.assert_awaited_once_with(55, "1m")
    explicit_view = explicit_interaction.followup.send.call_args.kwargs["view"]
    assert isinstance(explicit_view, AnalyticsExplorerView)
    assert explicit_view.current_range == "1m"


async def test_analytics_explorer_view_layout_limits_and_defaults() -> None:
    report_7d = _make_report(range_key="7d")
    analytics = MagicMock()
    view = AnalyticsExplorerView(
        invoker_id=100,
        guild_id=1,
        analytics=analytics,
        initial_range="7d",
        initial_category="overview",
        initial_report=report_7d,
    )

    rows: dict[int, list[discord.ui.Item[Any]]] = {}
    for child in view.children:
        row_idx = child.row if child.row is not None else 0
        rows.setdefault(row_idx, []).append(child)

    assert len(rows[0]) == 1
    assert isinstance(rows[0][0], discord.ui.Select)
    select = rows[0][0]
    assert [opt.value for opt in select.options] == list(RANGE_KEYS)
    assert [opt.value for opt in select.options if opt.default] == ["7d"]

    assert len(rows[1]) == 4
    assert all(isinstance(item, discord.ui.Button) for item in rows[1])
    for row_items in rows.values():
        assert len(row_items) <= 5

    buttons = [item for item in rows[1] if isinstance(item, discord.ui.Button)]
    styles_by_label = {btn.label: btn.style for btn in buttons}
    assert styles_by_label == {
        "Overview": discord.ButtonStyle.primary,
        "Operations": discord.ButtonStyle.secondary,
        "Community": discord.ButtonStyle.secondary,
        "Activity": discord.ButtonStyle.secondary,
    }


async def test_analytics_explorer_view_rejects_non_invoker_ephemerally() -> None:
    report_7d = _make_report(range_key="7d")
    analytics = MagicMock()
    view = AnalyticsExplorerView(
        invoker_id=100,
        guild_id=1,
        analytics=analytics,
        initial_range="7d",
        initial_category="overview",
        initial_report=report_7d,
    )

    outsider_for_select = _make_interaction(user_id=999)
    assert await view.interaction_check(outsider_for_select) is False
    outsider_for_select.response.send_message.assert_awaited_once()
    assert outsider_for_select.response.send_message.call_args.kwargs["ephemeral"] is True

    outsider_for_button = _make_interaction(user_id=999)
    assert await view.interaction_check(outsider_for_button) is False
    outsider_for_button.response.send_message.assert_awaited_once()
    assert outsider_for_button.response.send_message.call_args.kwargs["ephemeral"] is True


async def test_analytics_explorer_view_range_switch_fetches_once_and_uses_cache() -> None:
    report_7d = _make_report(range_key="7d")
    report_1m = _make_report(range_key="1m")
    analytics = MagicMock()
    analytics.range_report = AsyncMock(return_value=report_1m)

    view = AnalyticsExplorerView(
        invoker_id=100,
        guild_id=42,
        analytics=analytics,
        initial_range="7d",
        initial_category="overview",
        initial_report=report_7d,
    )

    select = next(child for child in view.children if isinstance(child, discord.ui.Select))
    select_cb: Any = select.callback

    # First switch to uncached "1m" -> defers, queries once, edits original response
    call_order: list[str] = []
    interaction_1m = _make_interaction(user_id=100, guild_id=42)
    orig_defer = interaction_1m.response.defer

    async def _defer_and_log(*args: Any, **kwargs: Any) -> None:
        call_order.append("defer")
        await orig_defer(*args, **kwargs)

    async def _fetch_and_log(guild_id: int, range_key: RangeKey) -> RangeReport:
        call_order.append(f"fetch:{range_key}")
        assert guild_id == 42
        return report_1m

    interaction_1m.response.defer = AsyncMock(side_effect=_defer_and_log)
    analytics.range_report = AsyncMock(side_effect=_fetch_and_log)

    select._values = ["1m"]
    await select_cb(interaction_1m)

    assert call_order == ["defer", "fetch:1m"]
    analytics.range_report.assert_awaited_once_with(42, "1m")
    assert view.current_range == "1m"
    assert [opt.value for opt in select.options if opt.default] == ["1m"]
    interaction_1m.edit_original_response.assert_awaited_once()
    edited_embed = interaction_1m.edit_original_response.call_args.kwargs["embed"]
    assert "(1m)" in (edited_embed.title or "")
    assert interaction_1m.edit_original_response.call_args.kwargs["view"] is view

    # Switch back to cached "7d" -> zero DB queries, uses response.edit_message
    analytics.range_report.reset_mock()
    interaction_7d = _make_interaction(user_id=100, guild_id=42)
    select._values = ["7d"]
    await select_cb(interaction_7d)

    analytics.range_report.assert_not_awaited()
    assert view.current_range == "7d"
    assert [opt.value for opt in select.options if opt.default] == ["7d"]
    interaction_7d.response.edit_message.assert_awaited_once()
    edited_7d = interaction_7d.response.edit_message.call_args.kwargs["embed"]
    assert "(7d)" in (edited_7d.title or "")


async def test_analytics_explorer_view_category_tabs_switch_without_db_queries() -> None:
    report_7d = _make_report(range_key="7d")
    analytics = MagicMock()
    analytics.range_report = AsyncMock()

    view = AnalyticsExplorerView(
        invoker_id=100,
        guild_id=42,
        analytics=analytics,
        initial_range="7d",
        initial_category="overview",
        initial_report=report_7d,
    )

    buttons_by_label = {
        child.label: child for child in view.children if isinstance(child, discord.ui.Button)
    }

    transitions: list[tuple[str, AnalyticsCategory, str]] = [
        ("Operations", "operations", "Operations analytics (7d)"),
        ("Community", "community", "Community analytics (7d)"),
        ("Activity", "activity", "Activity analytics (7d)"),
        ("Overview", "overview", "Analytics overview (7d)"),
    ]
    for label, expected_category, expected_title in transitions:
        interaction = _make_interaction(user_id=100, guild_id=42)
        btn = buttons_by_label[label]
        cb: Any = btn.callback
        await cb(interaction)

        assert view.current_category == expected_category
        interaction.response.edit_message.assert_awaited_once()
        embed = interaction.response.edit_message.call_args.kwargs["embed"]
        assert embed.title == expected_title
        for other_label, other_btn in buttons_by_label.items():
            expected_style = (
                discord.ButtonStyle.primary
                if other_label == label
                else discord.ButtonStyle.secondary
            )
            assert other_btn.style == expected_style

    analytics.range_report.assert_not_awaited()


async def test_analytics_explorer_view_timeout_disables_controls_and_suppresses_http_error() -> (
    None
):
    report_7d = _make_report(range_key="7d")
    analytics = MagicMock()
    view = AnalyticsExplorerView(
        invoker_id=100,
        guild_id=1,
        analytics=analytics,
        initial_report=report_7d,
    )

    message = MagicMock(spec=discord.Message)
    message.edit = AsyncMock()
    view.message = message

    await view.on_timeout()
    for child in view.children:
        if isinstance(child, discord.ui.Button | discord.ui.Select):
            assert child.disabled is True
    message.edit.assert_awaited_once_with(view=view)

    # HTTPException during timeout edit is suppressed quietly
    failing_view = AnalyticsExplorerView(
        invoker_id=100,
        guild_id=1,
        analytics=analytics,
        initial_report=report_7d,
    )
    failing_message = MagicMock(spec=discord.Message)
    failing_response = MagicMock()
    failing_response.status = 404
    failing_response.reason = "Not Found"
    failing_message.edit = AsyncMock(
        side_effect=discord.HTTPException(failing_response, "Unknown Message")
    )
    failing_view.message = failing_message

    await failing_view.on_timeout()
    failing_message.edit.assert_awaited_once_with(view=failing_view)


@pytest.mark.parametrize("range_key", RANGE_KEYS)
@pytest.mark.parametrize("category", ["overview", "operations", "community", "activity"])
def test_analytics_embeds_respect_discord_limits_with_long_coverage_notes(
    range_key: RangeKey,
    category: AnalyticsCategory,
) -> None:
    long_note = "coverage-note-" * 300
    coverage = {
        "business_events": CoverageSummary("complete", 1.0, 0, 0, None),
        "messages": CoverageSummary("partial", 0.72, 4, 19, long_note),
        "voice": CoverageSummary("unavailable", 0.0, 2, 0, long_note),
    }
    report = _make_report(range_key=range_key, coverage=coverage)
    embed = render_analytics_embed(report, category=category)
    _assert_embed_within_limits(embed)


def _assert_no_em_dash(embed: discord.Embed) -> None:
    assert "—" not in (embed.title or "")
    assert "—" not in (embed.description or "")
    if embed.footer and embed.footer.text:
        assert "—" not in embed.footer.text
    for field in embed.fields:
        assert "—" not in (field.name or "")
        assert "—" not in (field.value or "")


def _make_member(user_id: int, guild: Any) -> MagicMock:
    member = MagicMock(spec=discord.Member)
    member.id = user_id
    member.mention = f"<@{user_id}>"
    member.guild = guild
    member.roles = []
    return member


def _make_reputation_interaction(
    *,
    user_id: int = 100,
    guild_id: int | None = 1,
    response_done: bool = False,
) -> MagicMock:
    interaction = _make_interaction(
        user_id=user_id,
        guild_id=guild_id,
        response_done=response_done,
    )
    if guild_id is None:
        interaction.guild = None
        interaction.user = SimpleNamespace(id=user_id, mention=f"<@{user_id}>")
    else:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        interaction.guild = guild
        interaction.user = _make_member(user_id, guild)
    return interaction


def _make_fake_features(thresholds: ReputationThresholds | None = None) -> MagicMock:
    resolved = thresholds or ReputationThresholds()
    features = MagicMock()
    features.get = AsyncMock(
        return_value=SimpleNamespace(
            feature=FeatureName.REPUTATION,
            enabled=True,
            config={"thresholds": resolved.to_dict()},
        )
    )
    return features


async def test_ranked_leaderboard_tie_ranks_match_profile_rank_on_real_db(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "reputation_ties.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    try:
        repo = SQLAlchemyReputationRepository(database)
        service = ReputationService(repo)
        guild_id = 42

        seeded = [
            (101, 200),
            (102, 200),
            (103, 100),
            (104, 50),
        ]
        for user_id, points in seeded:
            await service.award(guild_id, user_id, "staff_award", points, actor_id=1)

        # Unrelated guild must not leak into guild 42 rankings.
        await service.award(999, 901, "staff_award", 500, actor_id=1)

        entries = await service.ranked_leaderboard(guild_id)
        assert entries == [
            RankedEntry(rank=1, user_id=101, points=200),
            RankedEntry(rank=1, user_id=102, points=200),
            RankedEntry(rank=3, user_id=103, points=100),
            RankedEntry(rank=4, user_id=104, points=50),
        ]

        for entry in entries:
            profile = await service.profile(guild_id, entry.user_id)
            assert entry.rank == profile.rank
            assert entry.points == profile.points

        assert await repo.count_ranked(guild_id) == 4
        assert await repo.leaderboard(guild_id, limit=2, offset=1) == [
            (102, 200),
            (103, 100),
        ]
        assert await repo.quiz_answer_stats(guild_id, 101) == (0, 0)
    finally:
        await database.close()


def test_render_rank_vs_profile_embed_distinction_and_tier_progress() -> None:
    thresholds = ReputationThresholds(builder=50, contributor=150, mentor=500)

    member_profile = ReputationProfile(
        guild_id=1,
        user_id=10,
        points=25,
        rank=8,
        event_counts={"community_message": 25},
    )
    builder_profile = ReputationProfile(
        guild_id=1,
        user_id=11,
        points=100,
        rank=4,
        event_counts={"community_message": 40, "quiz_answer": 6},
    )
    contributor_profile = ReputationProfile(
        guild_id=1,
        user_id=12,
        points=325,
        rank=2,
        event_counts={"staff_award": 2},
    )
    mentor_profile = ReputationProfile(
        guild_id=1,
        user_id=13,
        points=500,
        rank=1,
        event_counts={"staff_award": 5, "quiz_answer": 10},
    )

    for profile, expected_tier, expected_next in [
        (member_profile, "Member", "Builder"),
        (builder_profile, "Builder", "Contributor"),
        (contributor_profile, "Contributor", "Mentor"),
    ]:
        rank_embed = render_rank_embed(f"<@{profile.user_id}>", profile, thresholds)
        _assert_embed_within_limits(rank_embed)
        _assert_no_em_dash(rank_embed)
        assert rank_embed.title == "Reputation rank"
        field_map = {field.name: field.value or "" for field in rank_embed.fields}
        assert field_map["Tier"] == expected_tier
        assert field_map["Rank"] == f"#{profile.rank}"
        assert field_map["Points"] == str(profile.points)
        progress_field = field_map["Next-tier progress"]
        assert "█" in progress_field or "░" in progress_field
        assert expected_next in progress_field
        field_names = " ".join(key for key in field_map if key is not None)
        assert "Activity" not in field_names
        assert "Quiz" not in field_names

    mentor_rank_embed = render_rank_embed("<@13>", mentor_profile, thresholds)
    _assert_embed_within_limits(mentor_rank_embed)
    _assert_no_em_dash(mentor_rank_embed)
    mentor_fields = {field.name: field.value or "" for field in mentor_rank_embed.fields}
    assert mentor_fields["Tier"] == "Mentor"
    assert mentor_fields["Next-tier progress"] == "Mentor (max tier reached)"

    # Profile embed includes activity breakdown and quiz accuracy, distinct from rank embed.
    long_counts = {f"event_kind_{idx:03d}": idx + 1 for idx in range(120)}
    rich_profile = ReputationProfile(
        guild_id=1,
        user_id=11,
        points=100,
        rank=4,
        event_counts=long_counts,
    )
    profile_embed = render_profile_embed(
        "<@11>",
        rich_profile,
        thresholds,
        quiz_correct=3,
        quiz_total=4,
    )
    _assert_embed_within_limits(profile_embed)
    _assert_no_em_dash(profile_embed)
    assert profile_embed.title == "Community profile"
    profile_fields = {field.name: field.value or "" for field in profile_embed.fields}
    assert profile_fields["Quiz accuracy"] == "75% (3/4)"
    assert "event_kind_000" in profile_fields["Activity breakdown"]


def test_render_leaderboard_pages_pagination_ties_empty_and_limits() -> None:
    empty_pages = render_leaderboard_pages([])
    assert len(empty_pages) == 1
    assert empty_pages[0].description == "No reputation data yet."
    assert empty_pages[0].footer.text == "Page 1 of 1 (0 ranked)"
    _assert_embed_within_limits(empty_pages[0])
    _assert_no_em_dash(empty_pages[0])

    with pytest.raises(ValueError, match="page_size"):
        render_leaderboard_pages([], page_size=0)

    entries_25 = [
        RankedEntry(
            rank=1 if idx < 2 else idx + 1,
            user_id=1000 + idx,
            points=500 - (0 if idx < 2 else idx * 10),
        )
        for idx in range(25)
    ]
    pages = render_leaderboard_pages(entries_25, page_size=10)
    assert len(pages) == 3
    assert pages[0].footer.text == "Page 1 of 3 (25 ranked)"
    assert pages[1].footer.text == "Page 2 of 3 (25 ranked)"
    assert pages[2].footer.text == "Page 3 of 3 (25 ranked)"
    assert "**#1** <@1000> - 500 points" in (pages[0].description or "")
    assert "**#1** <@1001> - 500 points" in (pages[0].description or "")
    assert "**#3** <@1002> - 480 points" in (pages[0].description or "")
    assert "**#25** <@1024> - 260 points" in (pages[2].description or "")
    for page in pages:
        _assert_embed_within_limits(page)
        _assert_no_em_dash(page)

    # Large page_size still respects 4096 description & 6000 total embed limits.
    huge_entries = [
        RankedEntry(rank=idx + 1, user_id=10**17 + idx, points=10000 - idx) for idx in range(250)
    ]
    huge_pages = render_leaderboard_pages(huge_entries, page_size=250)
    assert len(huge_pages) == 1
    _assert_embed_within_limits(huge_pages[0])
    _assert_no_em_dash(huge_pages[0])


async def test_reputation_cog_rank_profile_and_leaderboard_handlers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "cog_reputation.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    try:
        guild_id = 77
        now = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
        async with database.unit_of_work() as session:
            question = QuizQuestion(
                guild_id=guild_id,
                category="python",
                prompt="Q?",
                option_a="A",
                option_b="B",
                option_c="C",
                option_d="D",
                correct_index=0,
            )
            session.add(question)
            await session.flush()
            quiz_sessions = [
                QuizSession(
                    guild_id=guild_id,
                    channel_id=500,
                    question_id=question.id,
                    status="closed",
                    starts_at=now + timedelta(minutes=i * 10),
                    closes_at=now + timedelta(minutes=i * 10 + 5),
                )
                for i in range(3)
            ]
            session.add_all(quiz_sessions)
            await session.flush()
            session.add_all(
                [
                    QuizAnswer(
                        session_id=quiz_sessions[0].id,
                        guild_id=guild_id,
                        user_id=201,
                        answer_index=0,
                        is_correct=True,
                        answered_at=now,
                    ),
                    QuizAnswer(
                        session_id=quiz_sessions[1].id,
                        guild_id=guild_id,
                        user_id=201,
                        answer_index=0,
                        is_correct=True,
                        answered_at=now + timedelta(minutes=10),
                    ),
                    QuizAnswer(
                        session_id=quiz_sessions[2].id,
                        guild_id=guild_id,
                        user_id=201,
                        answer_index=1,
                        is_correct=False,
                        answered_at=now + timedelta(minutes=20),
                    ),
                ]
            )

        repo = SQLAlchemyReputationRepository(database)
        service = ReputationService(repo)
        for idx in range(12):
            await service.award(
                guild_id,
                201 + idx,
                "community_message",
                120 - idx * 5,
                source_ref=f"m:{idx}",
            )

        call_log: list[str] = []
        orig_profile = service.profile
        orig_quiz_stats = service.quiz_stats
        orig_ranked_leaderboard = service.ranked_leaderboard

        async def _logged_profile(gid: int, uid: int) -> ReputationProfile:
            call_log.append("db:profile")
            return await orig_profile(gid, uid)

        async def _logged_quiz_stats(gid: int, uid: int) -> tuple[int, int]:
            call_log.append("db:quiz_stats")
            return await orig_quiz_stats(gid, uid)

        async def _logged_ranked_leaderboard(gid: int) -> list[RankedEntry]:
            call_log.append("db:ranked_leaderboard")
            return await orig_ranked_leaderboard(gid)

        monkeypatch.setattr(service, "profile", _logged_profile)
        monkeypatch.setattr(service, "quiz_stats", _logged_quiz_stats)
        monkeypatch.setattr(service, "ranked_leaderboard", _logged_ranked_leaderboard)

        cog = ReputationCog(
            service=service,
            resources=MagicMock(),
            features=_make_fake_features(
                ReputationThresholds(builder=50, contributor=150, mentor=500)
            ),
        )

        # 1. /rank defers non-ephemerally BEFORE DB reads and sends compact rank embed.
        rank_interaction = _make_reputation_interaction(user_id=201, guild_id=guild_id)
        orig_rank_defer = rank_interaction.response.defer

        async def _rank_defer(*args: Any, **kwargs: Any) -> None:
            call_log.append(f"defer:{kwargs}")
            await orig_rank_defer(*args, **kwargs)

        rank_interaction.response.defer = AsyncMock(side_effect=_rank_defer)
        rank_cb: Any = cog.rank.callback
        await rank_cb(cog, rank_interaction)

        assert call_log[0] == "defer:{'thinking': True}"
        assert call_log[1:] == ["db:profile"]
        rank_embed = rank_interaction.followup.send.call_args.kwargs["embed"]
        assert rank_embed.title == "Reputation rank"
        assert "ephemeral" not in rank_interaction.followup.send.call_args.kwargs

        # 2. /profile defers non-ephemerally BEFORE DB reads and renders DB quiz accuracy.
        call_log.clear()
        profile_interaction = _make_reputation_interaction(user_id=201, guild_id=guild_id)
        orig_profile_defer = profile_interaction.response.defer

        async def _profile_defer(*args: Any, **kwargs: Any) -> None:
            call_log.append(f"defer:{kwargs}")
            await orig_profile_defer(*args, **kwargs)

        profile_interaction.response.defer = AsyncMock(side_effect=_profile_defer)
        profile_cb: Any = cog.profile.callback
        await profile_cb(cog, profile_interaction)

        assert call_log[0] == "defer:{'thinking': True}"
        assert "db:profile" in call_log[1:]
        assert "db:quiz_stats" in call_log[1:]
        profile_embed = profile_interaction.followup.send.call_args.kwargs["embed"]
        assert profile_embed.title == "Community profile"
        profile_fields = {f.name: f.value or "" for f in profile_embed.fields}
        assert profile_fields["Quiz accuracy"] == "67% (2/3)"

        # 3. /leaderboard defers BEFORE DB reads, attaches PaginatedEmbedView, sets view.message.
        call_log.clear()
        lb_interaction = _make_reputation_interaction(user_id=201, guild_id=guild_id)
        orig_lb_defer = lb_interaction.response.defer

        async def _lb_defer(*args: Any, **kwargs: Any) -> None:
            call_log.append(f"defer:{kwargs}")
            await orig_lb_defer(*args, **kwargs)

        lb_interaction.response.defer = AsyncMock(side_effect=_lb_defer)
        lb_cb: Any = cog.leaderboard.callback
        await lb_cb(cog, lb_interaction)

        assert call_log == ["defer:{'thinking': True}", "db:ranked_leaderboard"]
        lb_kwargs = lb_interaction.followup.send.call_args.kwargs
        assert lb_kwargs["wait"] is True
        view = lb_kwargs["view"]
        assert isinstance(view, PaginatedEmbedView)
        assert view.message is lb_interaction.followup.send.return_value
        assert len(view.pages) == 2
        assert view.current_embed.footer.text == "Page 1 of 2 (12 ranked)"

        # Page navigation works for invoker and rejects non-invoker ephemerally.
        outsider = _make_reputation_interaction(user_id=9999, guild_id=guild_id)
        assert await view.interaction_check(outsider) is False
        outsider.response.send_message.assert_awaited_once()
        assert outsider.response.send_message.call_args.kwargs["ephemeral"] is True

        next_interaction = _make_reputation_interaction(user_id=201, guild_id=guild_id)
        next_cb: Any = view.next_button.callback
        await next_cb(next_interaction)
        assert view.current_index == 1
        assert view.current_embed.footer.text == "Page 2 of 2 (12 ranked)"
        next_interaction.response.edit_message.assert_awaited_once_with(
            embed=view.current_embed,
            view=view,
        )

        prev_interaction = _make_reputation_interaction(user_id=201, guild_id=guild_id)
        prev_cb: Any = view.previous_button.callback
        await prev_cb(prev_interaction)
        assert view.current_index == 0
        assert view.current_embed.footer.text == "Page 1 of 2 (12 ranked)"
    finally:
        await database.close()


def _make_moderation_interaction(
    *,
    user_id: int = 100,
    guild_id: int | None = 1,
    response_done: bool = False,
) -> MagicMock:
    interaction = _make_interaction(
        user_id=user_id,
        guild_id=guild_id,
        response_done=response_done,
    )
    if guild_id is None:
        interaction.guild = None
        interaction.user = SimpleNamespace(id=user_id, mention=f"<@{user_id}>", display_name="User")
    else:
        guild = MagicMock(spec=discord.Guild)
        guild.id = guild_id
        guild.name = "Test Guild"
        interaction.guild = guild
        member = _make_member(user_id, guild)
        member.display_name = f"User{user_id}"
        interaction.user = member
    return interaction


async def test_moderation_history_page_real_db_pagination_and_beyond_100(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "moderation_history.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    try:
        repo = SQLAlchemyModerationRepository(database)
        service = ModerationService(repo)
        guild_id = 55
        target_id = 3001

        with pytest.raises(ValueError, match="page_size"):
            await service.history_page(guild_id, target_id, page_size=0)

        empty_page = await service.history_page(guild_id, target_id, page_index=3, page_size=5)
        assert empty_page == ModerationHistoryPage(
            cases=(),
            page_index=0,
            total_pages=1,
            total_cases=0,
            page_size=5,
        )

        # Seed 13 cases for target_id in guild 55, plus noise for another target and guild.
        for idx in range(1, 14):
            await service.create_case(
                guild_id,
                "warn",
                target_id,
                900 + idx,
                f"Reason #{idx}",
            )
        await service.create_case(guild_id, "warn", 3002, 999, "Other member")
        await service.create_case(999, "warn", target_id, 999, "Other guild")

        page_0 = await service.history_page(guild_id, target_id, page_index=0, page_size=5)
        page_1 = await service.history_page(guild_id, target_id, page_index=1, page_size=5)
        page_2 = await service.history_page(guild_id, target_id, page_index=2, page_size=5)
        clamped_low = await service.history_page(guild_id, target_id, page_index=-4, page_size=5)
        clamped_high = await service.history_page(guild_id, target_id, page_index=99, page_size=5)

        assert page_0.total_cases == 13
        assert page_0.total_pages == 3
        assert [c.reason for c in page_0.cases] == [
            "Reason #13",
            "Reason #12",
            "Reason #11",
            "Reason #10",
            "Reason #9",
        ]
        assert [c.reason for c in page_1.cases] == [
            "Reason #8",
            "Reason #7",
            "Reason #6",
            "Reason #5",
            "Reason #4",
        ]
        assert [c.reason for c in page_2.cases] == [
            "Reason #3",
            "Reason #2",
            "Reason #1",
        ]
        assert clamped_low == page_0
        assert clamped_high == page_2

        for page in (page_0, page_1, page_2):
            embed = render_moderation_history_page(
                "TargetMember",
                page.cases,
                page_index=page.page_index,
                total_pages=page.total_pages,
                total_cases=page.total_cases,
            )
            assert embed.footer.text == f"Page {page.page_index + 1} of 3 (13 total)"
            _assert_embed_within_limits(embed)
            _assert_no_em_dash(embed)

        # Unbounded pagination beyond 100 cases (seed 108 total cases for user 4001).
        unbounded_target = 4001
        for idx in range(1, 109):
            await service.create_case(
                guild_id,
                "warn",
                unbounded_target,
                800,
                f"Bulk case {idx}",
            )

        last_page = await service.history_page(
            guild_id, unbounded_target, page_index=21, page_size=5
        )
        assert last_page.total_cases == 108
        assert last_page.total_pages == 22
        assert last_page.page_index == 21
        assert [c.reason for c in last_page.cases] == [
            "Bulk case 3",
            "Bulk case 2",
            "Bulk case 1",
        ]
        last_embed = render_moderation_history_page(
            "BulkUser",
            last_page.cases,
            page_index=last_page.page_index,
            total_pages=last_page.total_pages,
            total_cases=last_page.total_cases,
        )
        assert last_embed.footer.text == "Page 22 of 22 (108 total)"
        _assert_embed_within_limits(last_embed)
    finally:
        await database.close()


def test_moderation_pure_renderers_enforce_limits_and_formatting() -> None:
    now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    long_reason = "R" * 1000
    long_cases = [
        ModerationCaseRecord(
            id=100 + idx,
            guild_id=1,
            action="timeout",
            target_id=200,
            moderator_id=300 + idx,
            reason=long_reason,
            created_at=now + timedelta(minutes=idx),
            expires_at=now + timedelta(hours=idx + 1),
        )
        for idx in range(5)
    ]

    history_embed = render_moderation_history_page(
        "Member" * 60,
        long_cases,
        page_index=0,
        total_pages=2,
        total_cases=10,
    )
    assert history_embed.color == discord.Color.orange()
    assert history_embed.footer.text == "Page 1 of 2 (10 total)"
    assert len(history_embed.fields) == 5
    for idx, field in enumerate(history_embed.fields):
        assert field.name == f"Case #{100 + idx} | timeout"
        assert field.inline is False
        assert field.value is not None
        assert len(field.value) <= DISCORD_FIELD_VALUE_LIMIT
        assert "**Moderator:** <@" in field.value
        assert "**Reason:**" in field.value
        assert "**When:** <t:" in field.value
        assert "**Expires:** <t:" in field.value
    _assert_embed_within_limits(history_embed)
    _assert_no_em_dash(history_embed)

    empty_history_embed = render_moderation_history_page(
        "CleanMember",
        [],
        page_index=0,
        total_pages=1,
        total_cases=0,
    )
    assert empty_history_embed.description == "No moderation cases found."
    assert empty_history_embed.footer.text == "Page 1 of 1 (0 total)"
    _assert_embed_within_limits(empty_history_embed)
    _assert_no_em_dash(empty_history_embed)

    audit_case = ModerationCaseRecord(
        id=42,
        guild_id=1,
        action="timeout",
        target_id=200,
        moderator_id=300,
        reason="X" * 1500,
        created_at=now,
        expires_at=now + timedelta(minutes=30),
    )
    audit_embed = render_moderation_audit_embed(audit_case)
    assert audit_embed.title == "Moderation case #42"
    assert audit_embed.color == discord.Color.orange()
    assert audit_embed.timestamp == now
    audit_fields = {field.name: field.value or "" for field in audit_embed.fields}
    assert audit_fields["Action"] == "timeout"
    assert audit_fields["Target"] == "<@200>"
    assert audit_fields["Moderator"] == "<@300>"
    assert len(audit_fields["Reason"]) <= DISCORD_FIELD_VALUE_LIMIT
    assert audit_fields["Expires"].startswith("<t:")
    _assert_embed_within_limits(audit_embed)
    _assert_no_em_dash(audit_embed)

    dm_case = ModerationCaseRecord(
        id=42,
        guild_id=1,
        action="timeout",
        target_id=200,
        moderator_id=300,
        reason="Y" * 5000,
        created_at=now,
        expires_at=now + timedelta(minutes=30),
    )
    dm_embed = render_moderation_dm_embed("Marwie Server", dm_case)
    assert dm_embed.title == "Moderation action: timeout"
    assert dm_embed.color == discord.Color.orange()
    assert dm_embed.description is not None
    assert "**Server:** Marwie Server" in dm_embed.description
    assert "**Reason:** " in dm_embed.description
    assert "**Expires:** <t:" in dm_embed.description
    assert dm_embed.footer.text == "Case #42"
    _assert_embed_within_limits(dm_embed)
    _assert_no_em_dash(dm_embed)

    pending_dm_case = ModerationCaseRecord(
        id=0,
        guild_id=1,
        action="kick",
        target_id=200,
        moderator_id=300,
        reason="Rule violation",
        created_at=now,
    )
    pending_dm_embed = render_moderation_dm_embed("Marwie Server", pending_dm_case)
    assert pending_dm_embed.footer.text is None
    _assert_embed_within_limits(pending_dm_embed)


async def test_moderation_cog_history_pagination_and_notifications(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "cog_moderation.db"
    db_url = f"sqlite:///{db_path}"
    await upgrade_database(db_url)
    database = Database(db_url)
    try:
        repo = SQLAlchemyModerationRepository(database)
        service = ModerationService(repo)
        guild_id = 88
        target_id = 501

        call_log: list[str] = []
        orig_history_page = service.history_page

        async def _logged_history_page(
            gid: int,
            tid: int,
            *,
            page_index: int = 0,
            page_size: int = 5,
        ) -> ModerationHistoryPage:
            call_log.append(f"db:history_page:{page_index}")
            return await orig_history_page(
                gid,
                tid,
                page_index=page_index,
                page_size=page_size,
            )

        monkeypatch.setattr(service, "history_page", _logged_history_page)

        resources = MagicMock()
        audit_channel = MagicMock(spec=discord.TextChannel)
        audit_channel.send = AsyncMock()
        resources.get = AsyncMock(return_value=SimpleNamespace(discord_id=777))

        cog = ModerationCog(
            bot=MagicMock(),
            moderation=service,
            resources=resources,
            features=MagicMock(),
        )
        history_cb: Any = cog.history.callback

        target_member = _make_member(target_id, SimpleNamespace(id=guild_id))
        target_member.display_name = "ModTarget"
        target_member.send = AsyncMock()

        # 1. Empty history defers ephemerally BEFORE DB reads and replies ephemerally.
        empty_interaction = _make_moderation_interaction(user_id=900, guild_id=guild_id)
        orig_empty_defer = empty_interaction.response.defer

        async def _empty_defer(*args: Any, **kwargs: Any) -> None:
            call_log.append(f"defer:{kwargs}")
            await orig_empty_defer(*args, **kwargs)

        empty_interaction.response.defer = AsyncMock(side_effect=_empty_defer)
        await history_cb(cog, empty_interaction, target_member)

        assert call_log == [
            "defer:{'ephemeral': True, 'thinking': True}",
            "db:history_page:0",
        ]
        empty_interaction.followup.send.assert_awaited_once_with(
            f"No moderation cases found for {target_member.mention}.",
            ephemeral=True,
        )

        # 2. Seed 13 cases and invoke /history -> attaches ModerationHistoryView with view.message.
        for idx in range(1, 14):
            await service.create_case(guild_id, "warn", target_id, 900, f"Warning {idx}")

        call_log.clear()
        history_interaction = _make_moderation_interaction(user_id=900, guild_id=guild_id)
        orig_history_defer = history_interaction.response.defer

        async def _history_defer(*args: Any, **kwargs: Any) -> None:
            call_log.append(f"defer:{kwargs}")
            await orig_history_defer(*args, **kwargs)

        history_interaction.response.defer = AsyncMock(side_effect=_history_defer)
        await history_cb(cog, history_interaction, target_member)

        assert call_log == [
            "defer:{'ephemeral': True, 'thinking': True}",
            "db:history_page:0",
        ]
        send_kwargs = history_interaction.followup.send.call_args.kwargs
        assert send_kwargs["ephemeral"] is True
        assert send_kwargs["wait"] is True
        initial_embed = send_kwargs["embed"]
        assert initial_embed.footer.text == "Page 1 of 3 (13 total)"
        view = send_kwargs["view"]
        assert isinstance(view, ModerationHistoryView)
        assert view.message is history_interaction.followup.send.return_value
        assert view.previous_button.disabled is True
        assert view.next_button.disabled is False
        assert view.page_indicator.label == "Page 1 of 3"
        assert view.page_indicator.disabled is True

        # Non-invoker click is rejected ephemerally.
        outsider = _make_moderation_interaction(user_id=9999, guild_id=guild_id)
        assert await view.interaction_check(outsider) is False
        outsider.response.send_message.assert_awaited_once()
        assert outsider.response.send_message.call_args.kwargs["ephemeral"] is True

        # Invoker navigates Next -> Next -> Previous on demand.
        next_cb: Any = view.next_button.callback
        prev_cb: Any = view.previous_button.callback

        next_1 = _make_moderation_interaction(user_id=900, guild_id=guild_id)
        await next_cb(next_1)
        next_1.response.defer.assert_awaited_once()
        edited_1 = next_1.edit_original_response.call_args.kwargs["embed"]
        assert edited_1.footer.text == "Page 2 of 3 (13 total)"
        assert view.previous_button.disabled is False
        assert view.next_button.disabled is False
        assert view.page_indicator.label == "Page 2 of 3"

        next_2 = _make_moderation_interaction(user_id=900, guild_id=guild_id)
        await next_cb(next_2)
        edited_2 = next_2.edit_original_response.call_args.kwargs["embed"]
        assert edited_2.footer.text == "Page 3 of 3 (13 total)"
        assert view.previous_button.disabled is False
        assert view.next_button.disabled is True
        assert view.page_indicator.label == "Page 3 of 3"

        prev_1 = _make_moderation_interaction(user_id=900, guild_id=guild_id)
        await prev_cb(prev_1)
        edited_prev = prev_1.edit_original_response.call_args.kwargs["embed"]
        assert edited_prev.footer.text == "Page 2 of 3 (13 total)"
        assert view.previous_button.disabled is False
        assert view.next_button.disabled is False

        # Timeout disables all controls and suppresses HTTPException.
        await view.on_timeout()
        for child in view.children:
            if isinstance(child, discord.ui.Button | discord.ui.Select):
                assert child.disabled is True
        history_interaction.followup.send.return_value.edit.assert_awaited_once_with(view=view)

        failing_message = MagicMock(spec=discord.Message)
        failing_response = MagicMock()
        failing_response.status = 404
        failing_response.reason = "Not Found"
        failing_message.edit = AsyncMock(
            side_effect=discord.HTTPException(failing_response, "Unknown Message")
        )
        view.message = failing_message
        await view.on_timeout()
        failing_message.edit.assert_awaited_once_with(view=view)

        # 3. _notify_member and _post_audit_log use pure renderers.
        sample_case = await service.create_case(
            guild_id,
            "timeout",
            target_id,
            900,
            "Spamming",
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        assert await cog._notify_member(target_member, "Marwie Guild", sample_case) is True
        dm_sent_embed = target_member.send.call_args.kwargs["embed"]
        assert dm_sent_embed.title == "Moderation action: timeout"
        assert dm_sent_embed.footer.text == f"Case #{sample_case.id}"

        fake_guild = MagicMock(spec=discord.Guild)
        fake_guild.id = guild_id
        fake_guild.get_channel.return_value = audit_channel
        assert await cog._post_audit_log(fake_guild, sample_case) is True
        audit_sent_embed = audit_channel.send.call_args.kwargs["embed"]
        assert audit_sent_embed.title == f"Moderation case #{sample_case.id}"
    finally:
        await database.close()


def test_setup_status_renderer_pages_resources_and_empty_state() -> None:
    empty_pages = render_setup_status_pages([], [])
    assert len(empty_pages) == 2
    assert empty_pages[0].title == "Bot setup: Discord resources"
    assert empty_pages[0].description == "No Discord resources configured yet."
    assert empty_pages[0].footer.text == "Page 1 of 2 (Resources)"
    _assert_embed_within_limits(empty_pages[0])
    _assert_no_em_dash(empty_pages[0])

    items = [
        ResourceStatusItem(key=ResourceKey.MODERATION_LOG, label="<#1001>", stale=False),
        ResourceStatusItem(key=ResourceKey.LIVE_PING_ROLE, label="`2002`", stale=True),
        ResourceStatusItem(key=ResourceKey.QUIZ_CHANNEL, label="`3003` (stale)", stale=True),
        ResourceStatusItem(key=ResourceKey.SHOWCASE_FORUM, label="tag `4004`", stale=False),
    ]
    pages = render_setup_status_pages(items, [])
    assert len(pages) == 2
    page1 = pages[0]
    desc = page1.description or ""
    assert "`moderation_log`: <#1001>" in desc
    assert "`live_ping_role`: `2002` (stale)" in desc
    assert "`quiz_channel`: `3003` (stale)" in desc
    assert "(stale) (stale)" not in desc
    assert "`showcase_forum`: tag `4004`" in desc
    assert page1.footer.text == "Page 1 of 2 (Resources | 2 stale)"
    _assert_embed_within_limits(page1)
    _assert_no_em_dash(page1)


def test_setup_status_renderer_features_configs_and_malformed_json() -> None:
    guild_id = 55
    feature_records = [
        FeatureConfigRecord(guild_id, FeatureName.VOICE, False, {}),
        FeatureConfigRecord(
            guild_id,
            FeatureName.REPUTATION,
            True,
            {"thresholds": {"builder": 25, "contributor": 100, "mentor": 300}},
        ),
        FeatureConfigRecord(guild_id, FeatureName.QUIZZES, True, {"interval_hours": 12}),
        FeatureConfigRecord(
            guild_id, FeatureName.MESSAGE_LOGS, True, {"ignored_channel_ids": [11, 22]}
        ),
        FeatureConfigRecord(
            guild_id,
            FeatureName.ANONYMOUS_QUESTIONS,
            True,
            {"daily_limit": 5, "cooldown_minutes": 15},
        ),
        FeatureConfigRecord(
            guild_id,
            FeatureName.ANALYTICS,
            True,
            {
                "passive_enabled": True,
                "allowlist_mode": "explicit",
                "allowed_channel_ids": [101, 102],
                "excluded_channel_ids": [201],
                "report_cadence_hours": 24,
            },
        ),
    ]

    pages = render_setup_status_pages([], feature_records)
    page2 = pages[1]
    assert page2.title == "Bot setup: Features and settings"
    assert page2.footer.text == "Page 2 of 2 (Features and settings)"
    desc = page2.description or ""
    for feature in FeatureName:
        assert f"`{feature.value}`:" in desc
    assert "`voice`: **disabled**" in desc
    assert "`moderation`: **enabled**" in desc
    assert "thresholds: 25/100/300" in desc
    assert "interval: every 12h" in desc
    assert "2 ignored channel" in desc
    assert "limit: 5/day, cooldown: 15m" in desc
    assert "passive telemetry: enabled (explicit, 2 allowlisted)" in desc
    assert "1 excluded channel" in desc
    assert "cadence: 24h" in desc
    _assert_embed_within_limits(page2)
    _assert_no_em_dash(page2)

    # Default analytics shows passive telemetry disabled; corrupt config JSON degrades gracefully.
    malformed_records = [
        FeatureConfigRecord(guild_id, FeatureName.REPUTATION, True, {"thresholds": "corrupt"}),
        FeatureConfigRecord(guild_id, FeatureName.QUIZZES, True, {"interval_hours": "bad"}),
        FeatureConfigRecord(
            guild_id, FeatureName.MESSAGE_LOGS, True, {"ignored_channel_ids": "nope"}
        ),
        FeatureConfigRecord(guild_id, FeatureName.ANONYMOUS_QUESTIONS, True, {"daily_limit": 0}),
    ]
    malformed_pages = render_setup_status_pages([], malformed_records)
    malformed_desc = malformed_pages[1].description or ""
    assert "passive telemetry: disabled" in malformed_desc
    assert malformed_desc.count("invalid config") == 4
    _assert_embed_within_limits(malformed_pages[1])
    _assert_no_em_dash(malformed_pages[1])


def test_setup_status_renderer_enforces_discord_embed_limits() -> None:
    many_resources = [
        ResourceStatusItem(
            key=ResourceKey.MODERATION_LOG,
            label="L" * 120,
            stale=(idx % 2 == 0),
        )
        for idx in range(80)
    ]
    huge_features = [
        FeatureConfigRecord(
            1,
            FeatureName.ANALYTICS,
            True,
            {
                "passive_enabled": True,
                "allowlist_mode": "public_non_sensitive",
                "allowed_channel_ids": list(range(1, 300)),
                "excluded_channel_ids": list(range(300, 600)),
                "report_cadence_hours": 12,
            },
        )
    ]
    pages = render_setup_status_pages(many_resources, huge_features)
    assert len(pages) == 2
    for page in pages:
        _assert_embed_within_limits(page)
        _assert_no_em_dash(page)


async def test_configuration_cog_setup_status_defers_and_paginates() -> None:
    guild = MagicMock(spec=discord.Guild)
    guild.id = 321

    live_channel = MagicMock(spec=discord.TextChannel)
    live_channel.mention = "<#1001>"
    live_role = MagicMock(spec=discord.Role)
    live_role.mention = "<@&2002>"

    guild.get_channel.side_effect = lambda cid: live_channel if cid == 1001 else None
    guild.get_role.side_effect = lambda rid: live_role if rid == 2002 else None

    call_log: list[str] = []

    resource_records = [
        GuildResourceRecord(321, ResourceKey.MODERATION_LOG, ResourceType.CHANNEL, 1001, 1),
        GuildResourceRecord(321, ResourceKey.BOT_LOG, ResourceType.CHANNEL, 9001, 1),
        GuildResourceRecord(321, ResourceKey.LIVE_PING_ROLE, ResourceType.ROLE, 2002, 1),
        GuildResourceRecord(321, ResourceKey.BUILDER_ROLE, ResourceType.ROLE, 9002, 1),
        GuildResourceRecord(321, ResourceKey.SHOWCASE_FORUM, ResourceType.FORUM_TAG, 5005, 1),
    ]
    feature_records = [
        FeatureConfigRecord(
            321,
            FeatureName.REPUTATION,
            True,
            {"thresholds": {"builder": 25, "contributor": 100, "mentor": 300}},
        ),
        FeatureConfigRecord(
            321,
            FeatureName.ANALYTICS,
            True,
            {"passive_enabled": True, "allowlist_mode": "explicit", "allowed_channel_ids": [1001]},
        ),
    ]

    async def _list_resources(gid: int) -> list[GuildResourceRecord]:
        call_log.append(f"db:resources:{gid}")
        return resource_records

    async def _list_features(gid: int) -> list[FeatureConfigRecord]:
        call_log.append(f"db:features:{gid}")
        return feature_records

    resources = MagicMock()
    resources.list_for_guild = AsyncMock(side_effect=_list_resources)
    features = MagicMock()
    features.list_for_guild = AsyncMock(side_effect=_list_features)

    cog = ConfigurationCog(
        bot=MagicMock(),
        resources=resources,
        features=features,
        provisioner=MagicMock(),
        role_view=MagicMock(),
    )
    status_cb: Any = cog.status.callback

    # 1. Outside guild returns ephemeral notice without defer or DB reads.
    dm_interaction = _make_interaction(user_id=77, guild_id=None)
    dm_interaction.guild = None
    await status_cb(cog, dm_interaction)
    dm_interaction.response.send_message.assert_awaited_once_with(
        "This command only works in a server.", ephemeral=True
    )
    assert call_log == []

    # 2. In guild: defers ephemerally BEFORE DB reads, attaches PaginatedEmbedView + message.
    interaction = _make_interaction(user_id=77, guild_id=321)
    interaction.guild = guild
    orig_defer = interaction.response.defer

    async def _logged_defer(*args: Any, **kwargs: Any) -> None:
        call_log.append(f"defer:{kwargs}")
        await orig_defer(*args, **kwargs)

    interaction.response.defer = AsyncMock(side_effect=_logged_defer)
    await status_cb(cog, interaction)

    assert call_log == [
        "defer:{'ephemeral': True, 'thinking': True}",
        "db:resources:321",
        "db:features:321",
    ]
    send_kwargs = interaction.followup.send.call_args.kwargs
    assert send_kwargs["ephemeral"] is True
    assert send_kwargs["wait"] is True
    view = send_kwargs["view"]
    assert isinstance(view, PaginatedEmbedView)
    assert view.message is interaction.followup.send.return_value
    assert len(view.pages) == 2

    page1_desc = view.current_embed.description or ""
    assert "`moderation_log`: <#1001>" in page1_desc
    assert "`bot_log`: `9001` (stale)" in page1_desc
    assert "`live_ping_role`: <@&2002>" in page1_desc
    assert "`builder_role`: `9002` (stale)" in page1_desc
    assert "`showcase_forum`: tag `5005`" in page1_desc
    assert "(stale)" not in "`showcase_forum`: tag `5005`"
    assert view.current_embed.footer.text == "Page 1 of 2 (Resources | 2 stale)"

    # Non-invoker click rejected ephemerally.
    outsider = _make_interaction(user_id=999, guild_id=321)
    assert await view.interaction_check(outsider) is False
    outsider.response.send_message.assert_awaited_once()
    assert outsider.response.send_message.call_args.kwargs["ephemeral"] is True

    # Invoker switches to Page 2 and back to Page 1.
    next_interaction = _make_interaction(user_id=77, guild_id=321)
    next_cb: Any = view.next_button.callback
    await next_cb(next_interaction)
    assert view.current_index == 1
    assert view.current_embed.title == "Bot setup: Features and settings"
    assert "thresholds: 25/100/300" in (view.current_embed.description or "")
    assert "passive telemetry: enabled (explicit, 1 allowlisted)" in (
        view.current_embed.description or ""
    )

    prev_interaction = _make_interaction(user_id=77, guild_id=321)
    prev_cb: Any = view.previous_button.callback
    await prev_cb(prev_interaction)
    assert view.current_index == 0
    assert view.current_embed.title == "Bot setup: Discord resources"

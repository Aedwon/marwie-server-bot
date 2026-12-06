from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import discord
import pytest

from marwie_bot.features.tickets.transcript import capture_boundary, capture_transcript, manifest


def fake_history(count: int, *, forwarded: bool = False) -> Any:
    channel = MagicMock(spec=discord.TextChannel, id=42)
    messages = [
        SimpleNamespace(
            id=index,
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            author=SimpleNamespace(id=9),
            content=f"Line {index}\nMultiline café",
            reference=None,
            attachments=[],
            embeds=[],
            stickers=[],
            message_snapshots=[SimpleNamespace(content="Forwarded text")] if forwarded else [],
        )
        for index in range(1, count + 1)
    ]

    async def history(**kwargs: Any) -> Any:
        if kwargs.get("limit") == 1:
            for message in messages[-1:]:
                yield message
        else:
            assert kwargs["limit"] is None
            assert kwargs["oldest_first"] is True
            for message in messages:
                if message.id < kwargs["before"].id:
                    yield message

    channel.history.side_effect = history
    return channel


@pytest.mark.parametrize("count", [0, 1, 500, 501, 1500])
async def test_capture_complete_chronological_history(count: int) -> None:
    channel = fake_history(count)
    boundary = await capture_boundary(channel)
    capture = await capture_transcript(
        channel, 5, boundary, content_available=True, part_limit=2048
    )
    assert capture.count == count
    assert capture.coverage == "complete"
    assert all(len(part) <= 2048 for part in capture.parts)
    text = "".join(part.decode("utf-8") for part in capture.parts)
    assert text.count("Multiline café") == count
    if count > 1:
        assert text.index("Message 1 |") < text.index(f"Message {count} |")
    refs = manifest(capture, 5, 7)
    assert len(refs) == len(capture.parts)
    assert len({part["filename"] for part in refs}) == len(refs)


async def test_missing_intent_and_deleted_boundary_are_incomplete() -> None:
    channel = fake_history(5)
    capture = await capture_transcript(channel, 5, 5, content_available=False, part_limit=2048)
    assert capture.coverage == "incomplete"
    capture = await capture_transcript(channel, 5, 6, content_available=True, part_limit=2048)
    assert capture.coverage == "incomplete"


async def test_forwarded_snapshot_cannot_report_complete_coverage() -> None:
    capture = await capture_transcript(
        fake_history(1, forwarded=True), 5, 1, content_available=True, part_limit=2048
    )
    assert capture.coverage == "incomplete"
    assert b"Forwarded" in b"".join(capture.parts)

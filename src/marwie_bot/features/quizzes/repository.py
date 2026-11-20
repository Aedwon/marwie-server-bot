from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, cast

from sqlalchemy import case, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from marwie_bot.db.models import QuizAnswer, QuizQuestion, QuizSession
from marwie_bot.db.session import Database
from marwie_bot.db.types import ensure_utc, utc_now
from marwie_bot.features.quizzes.service import QuizQuestionRecord, QuizSessionRecord


class SQLAlchemyQuizRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    @asynccontextmanager
    async def _write_session(self, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        if session is not None:
            yield session
            return
        async with self.database.unit_of_work() as active_session:
            yield active_session

    @asynccontextmanager
    async def _read_session(self, session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
        if session is not None:
            yield session
            return
        async with self.database.read_session() as active_session:
            yield active_session

    @staticmethod
    def _question(model: QuizQuestion) -> QuizQuestionRecord:
        return QuizQuestionRecord(
            model.id,
            model.guild_id,
            model.category,
            model.prompt,
            (model.option_a, model.option_b, model.option_c, model.option_d),
            model.correct_index,
            model.explanation,
            model.active,
        )

    @classmethod
    def _session(cls, model: QuizSession) -> QuizSessionRecord:
        return QuizSessionRecord(
            model.id,
            model.guild_id,
            model.channel_id,
            model.message_id,
            model.question_id,
            model.status,
            ensure_utc(model.closes_at),
            ensure_utc(model.result_posted_at) if model.result_posted_at is not None else None,
        )

    async def add_question(
        self,
        guild_id: int,
        category: str,
        prompt: str,
        options: tuple[str, str, str, str],
        correct_index: int,
        explanation: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> QuizQuestionRecord:
        model = QuizQuestion(
            guild_id=guild_id,
            category=category,
            prompt=prompt,
            option_a=options[0],
            option_b=options[1],
            option_c=options[2],
            option_d=options[3],
            correct_index=correct_index,
            explanation=explanation,
            active=True,
        )
        async with self._write_session(session) as active_session:
            active_session.add(model)
            await active_session.flush()
            return self._question(model)

    async def list_questions(
        self, guild_id: int, *, active_only: bool = False, session: AsyncSession | None = None
    ) -> list[QuizQuestionRecord]:
        async with self._read_session(session) as active_session:
            statement = select(QuizQuestion).where(QuizQuestion.guild_id == guild_id)
            if active_only:
                statement = statement.where(QuizQuestion.active.is_(True))
            statement = statement.order_by(QuizQuestion.id)
            models = (await active_session.execute(statement)).scalars().all()
            return [self._question(model) for model in models]

    async def update_question(
        self,
        guild_id: int,
        question_id: int,
        category: str,
        prompt: str,
        options: tuple[str, str, str, str],
        correct_index: int,
        explanation: str | None,
        *,
        session: AsyncSession | None = None,
    ) -> QuizQuestionRecord | None:
        async def _apply(active_session: AsyncSession) -> QuizQuestionRecord | None:
            model = (
                await active_session.execute(
                    select(QuizQuestion)
                    .where(
                        QuizQuestion.id == question_id,
                        QuizQuestion.guild_id == guild_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if model is None:
                return None
            open_session_id = (
                await active_session.execute(
                    select(QuizSession.id)
                    .where(
                        QuizSession.guild_id == guild_id,
                        QuizSession.question_id == question_id,
                        QuizSession.status == "open",
                    )
                    .limit(1)
                )
            ).scalar_one_or_none()
            if open_session_id is not None:
                raise ValueError(
                    "That question is currently being used by an open quiz. "
                    "Edit it after the quiz closes."
                )
            model.category = category
            model.prompt = prompt
            model.option_a = options[0]
            model.option_b = options[1]
            model.option_c = options[2]
            model.option_d = options[3]
            model.correct_index = correct_index
            model.explanation = explanation
            return self._question(model)

        async with self._write_session(session) as active_session:
            updated = await _apply(active_session)
            await active_session.flush()
            return updated

    async def set_question_active(
        self,
        guild_id: int,
        question_id: int,
        active: bool,
        *,
        session: AsyncSession | None = None,
    ) -> QuizQuestionRecord | None:
        async def _apply(active_session: AsyncSession) -> QuizQuestionRecord | None:
            model = (
                await active_session.execute(
                    select(QuizQuestion).where(
                        QuizQuestion.id == question_id,
                        QuizQuestion.guild_id == guild_id,
                    )
                )
            ).scalar_one_or_none()
            if model is None:
                return None
            model.active = active
            return self._question(model)

        async with self._write_session(session) as active_session:
            updated = await _apply(active_session)
            await active_session.flush()
            return updated

    async def random_question(self, guild_id: int) -> QuizQuestionRecord | None:
        async with self.database.read_session() as session:
            statement = (
                select(QuizQuestion)
                .where(
                    QuizQuestion.guild_id == guild_id,
                    QuizQuestion.active.is_(True),
                )
                .order_by(func.random())
                .limit(1)
            )
            model = (await session.execute(statement)).scalar_one_or_none()
            return self._question(model) if model is not None else None

    async def create_session(
        self, guild_id: int, channel_id: int, question_id: int, closes_at: datetime
    ) -> QuizSessionRecord:
        async with self.database.unit_of_work() as session:
            question = (
                await session.execute(
                    select(QuizQuestion)
                    .where(
                        QuizQuestion.id == question_id,
                        QuizQuestion.guild_id == guild_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if question is None:
                raise ValueError("That quiz question no longer exists in this server.")
            model = QuizSession(
                guild_id=guild_id,
                channel_id=channel_id,
                question_id=question_id,
                status="open",
                starts_at=utc_now(),
                closes_at=ensure_utc(closes_at),
            )
            session.add(model)
            await session.flush()
            return self._session(model)

    async def attach_message(self, session_id: int, message_id: int) -> QuizSessionRecord:
        async with self.database.unit_of_work() as session:
            model = await session.get(QuizSession, session_id)
            if model is None:
                raise RuntimeError("Quiz session disappeared before message attachment")
            model.message_id = message_id
            await session.flush()
            return self._session(model)

    async def get_session_by_message(
        self,
        message_id: int,
        *,
        session: AsyncSession | None = None,
    ) -> QuizSessionRecord | None:
        async with self._read_session(session) as active_session:
            model = (
                await active_session.execute(
                    select(QuizSession).where(QuizSession.message_id == message_id)
                )
            ).scalar_one_or_none()
            return self._session(model) if model is not None else None

    async def get_question(
        self,
        question_id: int,
        *,
        session: AsyncSession | None = None,
    ) -> QuizQuestionRecord | None:
        async with self._read_session(session) as active_session:
            model = await active_session.get(QuizQuestion, question_id)
            return self._question(model) if model is not None else None

    async def lock_open_session(
        self,
        session_id: int,
        now: datetime,
        *,
        session: AsyncSession,
    ) -> bool:
        """Atomically assert and lock an open, unexpired quiz session in the active transaction."""
        current_time = ensure_utc(now)
        result = await session.execute(
            update(QuizSession)
            .where(
                QuizSession.id == session_id,
                QuizSession.status == "open",
                QuizSession.closes_at > current_time,
            )
            .values(status="open")
        )
        return int(cast(Any, result).rowcount or 0) == 1

    async def answer(
        self,
        session_id: int,
        guild_id: int,
        user_id: int,
        answer_index: int,
        correct: bool,
        *,
        session: AsyncSession | None = None,
    ) -> bool:
        async with self._write_session(session) as active_session:
            try:
                async with active_session.begin_nested():
                    active_session.add(
                        QuizAnswer(
                            session_id=session_id,
                            guild_id=guild_id,
                            user_id=user_id,
                            answer_index=answer_index,
                            is_correct=correct,
                            answered_at=utc_now(),
                        )
                    )
                    await active_session.flush()
            except IntegrityError:
                return False
            return True

    async def due_sessions(self, now: datetime) -> list[QuizSessionRecord]:
        cutoff = ensure_utc(now)
        async with self.database.read_session() as session:
            models = (
                (
                    await session.execute(
                        select(QuizSession).where(
                            QuizSession.status == "open", QuizSession.closes_at <= cutoff
                        )
                    )
                )
                .scalars()
                .all()
            )
            return [self._session(model) for model in models]

    async def next_open_close(self) -> datetime | None:
        async with self.database.read_session() as session:
            statement = (
                select(QuizSession.closes_at)
                .where(QuizSession.status == "open")
                .order_by(QuizSession.closes_at)
                .limit(1)
            )
            closes_at = (await session.execute(statement)).scalar_one_or_none()
            return ensure_utc(closes_at) if closes_at is not None else None

    @staticmethod
    async def _session_answer_counts(
        active_session: AsyncSession,
        session_id: int,
    ) -> tuple[int, int]:
        statement = select(
            func.count(QuizAnswer.id),
            func.coalesce(
                func.sum(case((QuizAnswer.is_correct.is_(True), 1), else_=0)),
                0,
            ),
        ).where(QuizAnswer.session_id == session_id)
        total_count, correct_count = (await active_session.execute(statement)).one()
        return int(cast(int, total_count)), int(cast(int, correct_count))

    async def session_answer_counts(
        self,
        session_id: int,
        *,
        session: AsyncSession | None = None,
    ) -> tuple[int, int]:
        async with self._read_session(session) as active_session:
            return await self._session_answer_counts(active_session, session_id)

    async def try_close_session(
        self,
        session_id: int,
        *,
        now: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> tuple[bool, int, int]:
        """Conditionally close an open quiz session and return ``(closed, total, correct)``."""
        closed_at = ensure_utc(now) if now is not None else utc_now()
        async with self._write_session(session) as active_session:
            result = await active_session.execute(
                update(QuizSession)
                .where(QuizSession.id == session_id, QuizSession.status == "open")
                .values(status="closed", closed_at=closed_at)
            )
            closed = int(cast(Any, result).rowcount or 0) == 1
            total, correct = await self._session_answer_counts(active_session, session_id)
            return closed, total, correct

    async def close_session(
        self,
        session_id: int,
        *,
        now: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> tuple[int, int]:
        _, total, correct = await self.try_close_session(session_id, now=now, session=session)
        return total, correct

    async def claim_result_announcement(
        self, session_id: int, *, session: AsyncSession | None = None
    ) -> bool:
        async with self._write_session(session) as active_session:
            result = await active_session.execute(
                update(QuizSession)
                .where(
                    QuizSession.id == session_id,
                    QuizSession.status == "closed",
                    QuizSession.result_posted_at.is_(None),
                )
                .values(status="announcing")
            )
            return int(cast(Any, result).rowcount or 0) == 1

    async def release_result_announcement(
        self, session_id: int, *, session: AsyncSession | None = None
    ) -> None:
        async with self._write_session(session) as active_session:
            await active_session.execute(
                update(QuizSession)
                .where(
                    QuizSession.id == session_id,
                    QuizSession.status == "announcing",
                    QuizSession.result_posted_at.is_(None),
                )
                .values(status="closed")
            )

    async def mark_result_posted(
        self,
        session_id: int,
        *,
        posted_at: datetime | None = None,
        session: AsyncSession | None = None,
    ) -> None:
        timestamp = ensure_utc(posted_at) if posted_at is not None else utc_now()
        async with self._write_session(session) as active_session:
            await active_session.execute(
                update(QuizSession)
                .where(QuizSession.id == session_id)
                .values(status="closed", result_posted_at=timestamp)
            )

    async def mark_result_interrupted(
        self,
        session_id: int,
        *,
        session: AsyncSession | None = None,
    ) -> None:
        async with self._write_session(session) as active_session:
            await active_session.execute(
                update(QuizSession).where(QuizSession.id == session_id).values(status="interrupted")
            )

    async def unannounced_closed_sessions(
        self,
        *,
        session: AsyncSession | None = None,
    ) -> list[QuizSessionRecord]:
        async with self._read_session(session) as active_session:
            models = (
                (
                    await active_session.execute(
                        select(QuizSession)
                        .where(
                            QuizSession.status == "closed",
                            QuizSession.result_posted_at.is_(None),
                        )
                        .order_by(QuizSession.id)
                    )
                )
                .scalars()
                .all()
            )
            return [self._session(model) for model in models]

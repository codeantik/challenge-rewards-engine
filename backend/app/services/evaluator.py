"""The generic, data-driven evaluator (CLAUDE.md invariant #3, #5).

Called by the worker with one `Event`; finds every currently-active
challenge listening for that `event_type`, asks the strategy registry to
compute the affected user's progress, and upserts the result. This module
never branches on `challenge.type` — that's `app/services/strategies.py`'s
job alone.

Doesn't commit — the caller (the worker, in the same transaction as the job
status update) owns that, same convention as `ingest_event`.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.challenge import Challenge, ChallengeStatus
from app.models.event import Event
from app.models.progress import Progress
from app.services.rewards import completion_key, disburse_reward
from app.services.strategies import STRATEGIES, StrategyResult


async def _upsert_progress(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    challenge_id: uuid.UUID,
    result: StrategyResult,
    as_of: datetime,
) -> None:
    stmt = pg_insert(Progress).values(
        user_id=user_id,
        challenge_id=challenge_id,
        current_value=result.current_value,
        target_value=result.target_value,
        is_complete=result.is_complete,
        completed_at=as_of if result.is_complete else None,
        # Time of the latest event reflected here, not of this write: readers
        # use it to tell which week/streak the row belongs to.
        updated_at=as_of,
    )
    stmt = stmt.on_conflict_do_update(
        index_elements=[Progress.user_id, Progress.challenge_id],
        set_={
            "current_value": stmt.excluded.current_value,
            "target_value": stmt.excluded.target_value,
            "is_complete": stmt.excluded.is_complete,
            "completed_at": stmt.excluded.completed_at,
            "updated_at": func.greatest(Progress.updated_at, stmt.excluded.updated_at),
        },
    )
    await db.execute(stmt)


async def evaluate_event(db: AsyncSession, event: Event) -> None:
    """Re-evaluate every active challenge listening for `event.event_type`
    against `event.user_id`'s event history as of the event, and persist the
    result. Everything is judged at `event.created_at`: the queue can drain
    hours late, and that must not cost a user their week or streak.
    """
    tz = ZoneInfo(get_settings().forum_timezone)
    as_of = event.created_at

    # One evaluation per user at a time, else two workers can each count a
    # different snapshot and the smaller count may be written last.
    await db.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(str(event.user_id), 0)))
    )

    stmt = (
        select(Challenge, Progress.is_complete, Progress.updated_at)
        .outerjoin(
            Progress,
            (Progress.challenge_id == Challenge.id) & (Progress.user_id == event.user_id),
        )
        .where(
            Challenge.event_type == event.event_type,
            Challenge.status == ChallengeStatus.active.value,
        )
    )

    for challenge, was_complete, seen_at in (await db.execute(stmt)).all():
        same_period = seen_at is not None and completion_key(
            challenge, now=seen_at, tz=tz
        ) == completion_key(challenge, now=as_of, tz=tz)
        if was_complete and same_period:
            continue  # already finished and paid; nothing left to compute

        result = await STRATEGIES[challenge.type].evaluate(
            db, user_id=event.user_id, challenge=challenge, as_of=as_of
        )
        # An event older than what progress already reflects can still earn its
        # reward, but mustn't rewind the row to an earlier day's state.
        if (
            seen_at is None
            or as_of.astimezone(tz).date() >= seen_at.astimezone(tz).date()
            or (result.is_complete and same_period)
        ):
            await _upsert_progress(
                db, user_id=event.user_id, challenge_id=challenge.id, result=result, as_of=as_of
            )
        if result.is_complete:
            # The unique constraint on (user, challenge, completion_key) is
            # what prevents a double payout (invariant #4), not this `if`.
            await disburse_reward(db, user_id=event.user_id, challenge=challenge, as_of=as_of)

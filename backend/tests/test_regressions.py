"""Behaviour the happy-path suites miss: late evaluation, races, and inputs
that used to surface as a 500 or a wedged queue.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select, update

from app.core.config import Settings
from app.core.db import get_sessionmaker
from app.main import app
from app.models.challenge import Challenge
from app.models.event import Event
from app.models.job import Job, JobStatus
from app.models.progress import Progress
from app.models.reward import Reward
from app.models.user import User
from app.services.evaluator import evaluate_event
from app.services.strategies import week_bounds
from app.worker import MAX_ATTEMPTS, claim_and_process_one

PASSWORD = "correct-horse-battery"
UTC_TZ = ZoneInfo("UTC")


async def _login(client: AsyncClient, *, admin: bool = False) -> tuple[dict[str, str], uuid.UUID]:
    email = f"{uuid.uuid4().hex}@example.com"
    body = (
        await client.post("/api/auth/register", json={"email": email, "password": PASSWORD})
    ).json()["data"]
    user_id = uuid.UUID(body["user"]["id"])
    if admin:
        async with get_sessionmaker()() as db:
            await db.execute(update(User).where(User.id == user_id).values(role="admin"))
            await db.commit()
    return {"Authorization": f"Bearer {body['access_token']}"}, user_id


async def _challenge(**overrides: Any) -> Challenge:
    values: dict[str, Any] = {
        "name": "c",
        "type": "count",
        "event_type": "comment_posted",
        "rule_config": {"target": 1},
        "reward": {"type": "points", "amount": 10},
        "status": "active",
        "period": "one_time",
    }
    async with get_sessionmaker()() as db:
        challenge = Challenge(**(values | overrides))
        db.add(challenge)
        await db.commit()
        return challenge


async def _evaluate(user_id: uuid.UUID, *created: datetime, evaluate_last: int = 1) -> None:
    """Store all events first, then evaluate the last `evaluate_last` in order."""
    async with get_sessionmaker()() as db:
        events = [
            Event(event_type="comment_posted", user_id=user_id, payload={}, created_at=ts)
            for ts in created
        ]
        db.add_all(events)
        await db.commit()
        for event in events[-evaluate_last:]:
            await evaluate_event(db, event)
            await db.commit()


async def _progress(user_id: uuid.UUID) -> Progress:
    async with get_sessionmaker()() as db:
        return (await db.scalars(select(Progress).where(Progress.user_id == user_id))).one()


async def _reward_keys(user_id: uuid.UUID) -> list[str]:
    async with get_sessionmaker()() as db:
        stmt = select(Reward.completion_key).where(Reward.user_id == user_id)
        return sorted((await db.scalars(stmt)).all())


async def test_weekly_event_evaluated_after_the_reset_still_pays_its_own_week(
    client: AsyncClient,
) -> None:
    headers, user_id = await _login(client)
    await _challenge(period="weekly")
    monday, _ = week_bounds(datetime.now(UTC), UTC_TZ)
    sunday = monday - timedelta(minutes=5)

    await _evaluate(user_id, sunday)

    year, week, _ = sunday.date().isocalendar()
    assert await _reward_keys(user_id) == [f"{year}-W{week:02d}"]
    # ...while the new week reads as untouched rather than "Done".
    weekly = (await client.get("/api/challenges/weekly", headers=headers)).json()["data"]
    assert weekly[0]["progress"] is None


async def test_streak_completed_on_time_is_paid_even_if_evaluated_days_later(
    client: AsyncClient,
) -> None:
    headers, user_id = await _login(client)
    await _challenge(type="streak", rule_config={"length": 3})
    noon = datetime.combine(datetime.now(UTC).date(), time(12), tzinfo=UTC)

    await _evaluate(user_id, *(noon - timedelta(days=d) for d in (6, 5, 4)))

    assert await _reward_keys(user_id) == ["once"]
    # Finished one-time challenges stay finished once the streak lapses.
    active = (await client.get("/api/challenges", headers=headers)).json()["data"]
    assert active[0]["progress"]["is_complete"] is True
    await _evaluate(user_id, noon)
    assert (await _progress(user_id)).is_complete is True


async def test_broken_streak_stops_reading_as_partial_progress(client: AsyncClient) -> None:
    headers, user_id = await _login(client)
    await _challenge(type="streak", rule_config={"length": 5})
    noon = datetime.combine(datetime.now(UTC).date(), time(12), tzinfo=UTC)

    await _evaluate(user_id, noon - timedelta(days=4), noon - timedelta(days=3))

    active = (await client.get("/api/challenges", headers=headers)).json()["data"]
    assert active[0]["progress"] is None


async def test_older_event_does_not_overwrite_newer_progress(client: AsyncClient) -> None:
    _, user_id = await _login(client)
    await _challenge(period="weekly", rule_config={"target": 5})
    monday, _ = week_bounds(datetime.now(UTC), UTC_TZ)
    this_week, last_week = monday + timedelta(seconds=1), monday - timedelta(days=2)

    # Two events last week, one this week; the retried old one lands last.
    await _evaluate(user_id, last_week, this_week, last_week, evaluate_last=2)

    assert (await _progress(user_id)).current_value == 1


async def test_database_error_during_evaluation_fails_the_job_not_the_queue(
    client: AsyncClient,
) -> None:
    _, user_id = await _login(client)
    # Too big for rewards.amount (int4); bypasses the schema like legacy rows would.
    await _challenge(reward={"type": "points", "amount": 2**40})
    async with get_sessionmaker()() as db:
        event = Event(event_type="comment_posted", user_id=user_id, payload={})
        db.add(event)
        await db.flush()
        db.add(Job(event_id=event.event_id))
        await db.commit()

    for _ in range(MAX_ATTEMPTS):
        async with get_sessionmaker()() as db:
            assert await claim_and_process_one(db) is True
    async with get_sessionmaker()() as db:
        assert await claim_and_process_one(db) is False
        job = (await db.scalars(select(Job))).one()
        assert (job.status, job.attempts) == (JobStatus.failed.value, MAX_ATTEMPTS)
        assert await db.scalar(select(func.count()).select_from(Progress)) == 0


@pytest.mark.parametrize(
    "patch",
    [
        {"name": None},
        {"rule_config": None},
        {"reward": None},
        {"reward": {"type": "points", "amount": 2**31}},
        {"rule_config": {"target": 2**31}},
        {"end_at": "2020-01-01T00:00:00Z"},
    ],
)
async def test_patch_rejects_values_the_engine_cannot_store_or_run(
    client: AsyncClient, patch: dict[str, Any]
) -> None:
    headers, _ = await _login(client, admin=True)
    challenge = await _challenge(start_at=datetime(2026, 1, 1, tzinfo=UTC))
    url = f"/api/admin/challenges/{challenge.id}"
    response = await client.patch(url, json=patch, headers=headers)
    assert response.status_code == 422, response.text


async def test_create_rejects_a_window_that_ends_before_it_starts(client: AsyncClient) -> None:
    headers, _ = await _login(client, admin=True)
    body = {
        "name": "c",
        "type": "count",
        "event_type": "x",
        "rule_config": {"target": 1},
        "reward": {"type": "points", "amount": 1},
        # Mixed naive/aware must be compared, not crash.
        "start_at": "2026-02-02T00:00:00",
        "end_at": "2026-01-01T00:00:00Z",
    }
    response = await client.post("/api/admin/challenges", json=body, headers=headers)
    assert response.status_code == 422, response.text


async def test_reusing_another_users_event_id_does_not_return_their_event(
    client: AsyncClient,
) -> None:
    owner, _ = await _login(client)
    other, _ = await _login(client)
    body = {"event_id": str(uuid.uuid4()), "event_type": "x", "payload": {"secret": "s"}}
    assert (await client.post("/api/events", json=body, headers=owner)).status_code == 202
    response = await client.post("/api/events", json=body | {"payload": {}}, headers=other)
    assert response.status_code == 409
    assert "secret" not in response.text


async def test_remarking_the_same_solution_emits_one_event(client: AsyncClient) -> None:
    headers, _ = await _login(client)
    post = (
        await client.post("/api/posts", json={"title": "t", "body": "b"}, headers=headers)
    ).json()["data"]
    comment = (
        await client.post(f"/api/posts/{post['id']}/comments", json={"body": "c"}, headers=headers)
    ).json()["data"]
    for _ in range(3):
        url = f"/api/posts/{post['id']}/solution/{comment['id']}"
        assert (await client.patch(url, headers=headers)).status_code == 200
    async with get_sessionmaker()() as db:
        stmt = select(func.count()).where(Event.event_type == "solution_marked")
        assert await db.scalar(stmt) == 1


async def test_concurrent_views_and_comments_are_all_counted(client: AsyncClient) -> None:
    headers, _ = await _login(client)
    post = (
        await client.post("/api/posts", json={"title": "t", "body": "b"}, headers=headers)
    ).json()["data"]
    url = f"/api/posts/{post['id']}"
    await asyncio.gather(
        *(client.get(url, headers=headers) for _ in range(8)),
        *(client.post(f"{url}/comments", json={"body": "c"}, headers=headers) for _ in range(8)),
    )
    detail = (await client.get(url, headers=headers)).json()["data"]
    assert (detail["view_count"], detail["comment_count"]) == (9, 8)


async def test_concurrent_registration_conflicts_instead_of_crashing() -> None:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        body = {"email": "race@example.com", "password": PASSWORD}
        responses = await asyncio.gather(
            *(client.post("/api/auth/register", json=body) for _ in range(4))
        )
    assert sorted(r.status_code for r in responses) == [201, 409, 409, 409]


async def test_password_longer_than_bcrypts_72_bytes_works(client: AsyncClient) -> None:
    body = {"email": "long@example.com", "password": "é" * 100}
    assert (await client.post("/api/auth/register", json=body)).status_code == 201
    assert (await client.post("/api/auth/login", json=body)).status_code == 200


@pytest.mark.parametrize("raw", ['{"title": "a\\u0000", "body": "b"}', '{"title": NaN}'])
async def test_unstorable_input_is_a_422_not_a_500(raw: str) -> None:
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        headers, _ = await _login(client)
        response = await client.post(
            "/api/posts", content=raw, headers=headers | {"Content-Type": "application/json"}
        )
    assert response.status_code == 422, response.text


async def test_validation_errors_do_not_echo_the_submitted_password(client: AsyncClient) -> None:
    body = {"email": "x@example.com", "password": "short1"}
    response = await client.post("/api/auth/register", json=body)
    assert response.status_code == 422
    assert "short1" not in response.text


async def test_challenges_outside_their_window_are_not_listed(client: AsyncClient) -> None:
    headers, _ = await _login(client)
    now = datetime.now(UTC)
    await _challenge(end_at=now - timedelta(days=1))
    await _challenge(start_at=now + timedelta(days=1), type="streak", rule_config={"length": 2})
    for path in ("/api/challenges", "/api/users/me/streaks"):
        assert (await client.get(path, headers=headers)).json()["data"] == []


async def test_reward_pages_never_repeat_rows_created_together(client: AsyncClient) -> None:
    headers, user_id = await _login(client)
    for _ in range(7):
        await _challenge()
    await _evaluate(user_id, datetime.now(UTC))  # one transaction, so one shared created_at
    seen = [
        row["id"]
        for page in range(1, 8)
        for row in (
            await client.get(f"/api/users/me/rewards?limit=1&page={page}", headers=headers)
        ).json()["data"]
    ]
    assert len(set(seen)) == 7


def test_neon_channel_binding_param_is_not_passed_to_asyncpg() -> None:
    settings = Settings(
        database_url="postgresql://u:p@h/db?sslmode=require&channel_binding=require"
    )
    assert settings.database_url == "postgresql+asyncpg://u:p@h/db"
    assert settings.database_ssl is True


def test_week_bounds_span_monday_to_monday_across_dst() -> None:
    tz = ZoneInfo("America/New_York")
    start, end = week_bounds(datetime(2026, 3, 8, 23, 30, tzinfo=tz), tz)  # DST starts that day
    assert start == datetime(2026, 3, 2, tzinfo=tz)
    assert end == datetime(2026, 3, 9, tzinfo=tz)

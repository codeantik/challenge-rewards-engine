# Challenge Rewards Engine

An event-driven engine that tracks challenge progress and streaks, and grants each reward exactly once, even when the same event arrives twice.

It comes with a small community forum that uses it. Post, comment or mark a solution, and a background worker checks your challenges and pays out the points or badges.

## What it does

- **Never pays twice.** A repeated event gets its original response back, and the database itself refuses a second reward for the same completion.
- **Never loses work.** Each event and its job are saved in one transaction, so nothing is dropped if the server stops before the rules have run.
- **Counts and streaks.** Challenges can ask for a number of actions or a run of consecutive days, once or every week.
- **Configured, not coded.** Admins create, edit and archive challenges in a console, without a deploy.
- **A complete app around it.** Sign-up, feed, comments, progress charts, a weekly challenge widget and a rewards history.

## How it works

```mermaid
flowchart LR
    A[Forum action] --> B[FastAPI]
    B -->|one transaction| C[(events + jobs)]
    B -->|202 Accepted| A
    C --> D[Worker]
    D --> E[Evaluate each<br/>active challenge]
    E -->|one transaction| F[(progress + rewards)]
```

1. The API saves the event and a job together, then answers straight away. No rules run during the request.
2. A separate worker claims waiting jobs with `SELECT ... FOR UPDATE SKIP LOCKED`, so several workers can run side by side.
3. For each active challenge that listens for the event, a strategy works out the progress.
4. Progress, the reward and the finished job are saved in one transaction. A failed job is tried up to five times.

## Design decisions

**Progress is recalculated, not incremented.** Each check counts from the stored events, so running the same job twice gives the same answer.

**Exactly-once rewards come from a unique key.** A reward is unique per user, challenge and completion. That completion is `once` for one-time challenges and the ISO week, such as `2026-W27`, for weekly ones.

**The queue is PostgreSQL.** It keeps the event and its job in the same transaction, and there is no other service to run.

**A new challenge type is one class.** [`strategies.py`](backend/app/services/strategies.py) is the only place that knows the types. Adding one takes a strategy class and a line in the registry.

**One time zone for everyone.** Streak days and the Monday reset follow `FORUM_TIMEZONE`. A streak survives until a full day is missed, so today still counts as open.

## Tech stack

| Part | Built with |
|---|---|
| API and worker | Python 3.12, FastAPI, SQLAlchemy 2 (async), Alembic, Pydantic |
| Database and queue | PostgreSQL 16 |
| Web app | Next.js 16, React 19, TypeScript, Tailwind CSS, TanStack Query, Recharts |
| Quality | pytest, Ruff, mypy (strict) |

## Run it locally

You need Docker.

```bash
git clone https://github.com/codeantik/challenge-rewards-engine.git
cd challenge-rewards-engine
docker compose up --build
```

In a second terminal, add an admin and five sample challenges:

```bash
docker compose exec backend python -m app.scripts.seed
```

| | |
|---|---|
| Web app | http://localhost:3000 |
| API | http://localhost:8000/api |
| API docs | http://localhost:8000/docs |

The admin account is for local use. Its default login is in [`seed.py`](backend/app/scripts/seed.py); set `SEED_ADMIN_EMAIL` and `SEED_ADMIN_PASSWORD` before seeding any database that others can reach.

### See it work

1. Register at http://localhost:3000, create a post and comment on it.
2. The worker picks up the event within about a second and completes the "First Comment" challenge.
3. Open **Challenges** for your progress, which refreshes every 30 seconds, and **Profile** for the 10 points.

### Without Docker

Start PostgreSQL yourself, then:

```bash
cd backend
python -m venv .venv
source .venv/bin/activate    # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
cp .env.example .env         # set DATABASE_URL
alembic upgrade head
uvicorn app.main:app --reload
```

The worker is its own process. Run `python -m app.worker` from `backend/` in a second terminal, and the web app in a third:

```bash
cd frontend
npm install
cp .env.example .env.local
npm run dev
```

## Create a challenge

Sign in as an admin and open **Admin**, or call the API:

```bash
curl -X POST http://localhost:8000/api/admin/challenges \
  -H "Authorization: Bearer $ADMIN_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "Conversation Starter",
    "type": "count",
    "event_type": "comment_posted",
    "rule_config": {"target": 3},
    "reward": {"type": "points", "amount": 50},
    "status": "active",
    "period": "one_time"
  }'
```

| Field | Values |
|---|---|
| `type` | `count` with `{"target": N}`, or `streak` with `{"length": N}` |
| `period` | `one_time` or `weekly` |
| `reward.type` | Any name, such as `points` or `badge` |

## Tests

The tests use a real PostgreSQL database, set by `DATABASE_URL`. From `backend/`:

```bash
alembic upgrade head
pytest -q
ruff check .
mypy app
```

They cover repeated events, streak rules, worker retries, rewards granted exactly once, rate limiting and the API.

## Deployment

The repo is set up for free hosting plans:

| Part | Where | Setup |
|---|---|---|
| Database | Supabase or Neon | Use its connection string as `DATABASE_URL` |
| API | Render | [`render.yaml`](render.yaml). Migrations run on every start |
| Worker | GitHub Actions | [`drain-worker.yml`](.github/workflows/drain-worker.yml), with `DATABASE_URL` as a repository secret |
| Web app | Vercel | Root directory `frontend`, and `NEXT_PUBLIC_API_BASE_URL` pointing at the API |

The scheduled worker is free but slow: GitHub can leave hours between runs, and pauses the schedule after 60 days without repository activity. Start it by hand with `gh workflow run drain-worker.yml`, or run `python -m app.worker` on an always-on host for results within a second.

## Current limits

- The rate limit on `POST /api/events` (20 a minute per user by default) is kept in memory, so each API process counts separately.
- There is no leaderboard.

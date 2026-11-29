"""Real-Postgres tests for atomic budget reservations.

Run with a disposable Postgres URL, for example:

    AGENTMESH_TEST_DATABASE_URL=postgresql://agentmesh:agentmesh@localhost:55432/agentmesh \
      .venv/bin/python -m pytest tests/test_budget_concurrency.py -q

The tests skip when the variable is absent so ordinary unit runs stay hermetic.
"""

import asyncio
import os
import uuid

import pytest

from app.auth import generate_virtual_key
from app.budgets import CostGuard
from app.db import Database

DSN = os.environ.get("AGENTMESH_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DSN, reason="AGENTMESH_TEST_DATABASE_URL is not set")


@pytest.fixture
async def agent_db():
    assert DSN is not None
    database = Database(DSN, min_size=1, max_size=5)
    await database.init()
    agent_id = f"reserve-{uuid.uuid4().hex[:12]}"
    await database.upsert_agent(
        agent_id=agent_id,
        display_name="reservation test",
        budget_inr=1.0,
        alert_thresholds=[0.5, 0.8, 0.95],
        hard_limit=True,
        fallback_model=None,
    )
    try:
        yield database, agent_id
    finally:
        assert database.pool is not None
        async with database.pool.acquire() as conn:
            await conn.execute("DELETE FROM budget_reservations WHERE agent_id = $1", agent_id)
            await conn.execute("DELETE FROM usage_events WHERE agent_id = $1", agent_id)
            await conn.execute("DELETE FROM agents WHERE agent_id = $1", agent_id)
        await database.close()


@pytest.fixture
async def key_db(agent_db):
    """An unlimited agent with two hard-limited keys and one unlimited key."""
    database, agent_id = agent_db
    await database.upsert_agent(
        agent_id=agent_id,
        display_name="per-key test",
        budget_inr=1.0,
        alert_thresholds=[0.5, 0.8, 0.95],
        hard_limit=False,
        fallback_model=None,
    )
    key_ids: list[int] = []
    for budget in (0.5, 0.5, 0.0):
        _, prefix, key_hash = generate_virtual_key("budget-key")
        row = await database.create_key(
            "budget-key", prefix, key_hash, budget, hard_limit=budget > 0
        )
        key_ids.append(int(row["id"]))
    try:
        yield database, agent_id, key_ids
    finally:
        assert database.pool is not None
        for key_id in key_ids:
            async with database.pool.acquire() as conn:
                await conn.execute(
                    "DELETE FROM budget_reservations WHERE key_id = $1", key_id
                )
                await conn.execute("DELETE FROM usage_events WHERE key_id = $1", key_id)
                await conn.execute("DELETE FROM virtual_keys WHERE id = $1", key_id)


def usage_event(agent_id: str, cost: float) -> dict:
    return {
        "run_id": f"run-{uuid.uuid4().hex[:8]}",
        "agent_id": agent_id,
        "provider": "ollama",
        "model": "llama3.1",
        "route": "/v1/chat/completions",
        "prompt_tokens": 10,
        "compressed_prompt_tokens": 10,
        "completion_tokens": 5,
        "tokens_saved": 0,
        "estimated_cost_inr": cost,
        "estimated_cost_saved_inr": 0.0,
        "pii_redactions": 0,
        "schema_requested": False,
        "schema_passed": None,
    }


async def reservation_count(
    db: Database, agent_id: str, key_id: int | None = None
) -> int:
    assert db.pool is not None
    if key_id is None:
        value = await db.pool.fetchval(
            "SELECT COUNT(*) FROM budget_reservations WHERE agent_id = $1", agent_id
        )
    else:
        value = await db.pool.fetchval(
            "SELECT COUNT(*) FROM budget_reservations WHERE agent_id = $1 AND key_id = $2",
            agent_id,
            key_id,
        )
    return int(value)


async def test_concurrent_reservations_cannot_double_spend_last_rupee(agent_db) -> None:
    db, agent_id = agent_db
    guard = CostGuard(db)
    ids = [uuid.uuid4().hex, uuid.uuid4().hex]

    results = await asyncio.gather(
        *(guard.reserve(agent_id, 0.6, reservation_id) for reservation_id in ids)
    )

    assert sorted(results) == [False, True]
    assert await reservation_count(db, agent_id) == 1


async def test_release_frees_headroom(agent_db) -> None:
    db, agent_id = agent_db
    guard = CostGuard(db)
    reservation_id = uuid.uuid4().hex

    assert await guard.reserve(agent_id, 0.9, reservation_id) is True
    assert await reservation_count(db, agent_id) == 1
    await db.release_reservation(reservation_id)

    assert await reservation_count(db, agent_id) == 0
    assert await guard.reserve(agent_id, 0.9, uuid.uuid4().hex) is True


async def test_record_usage_releases_reservation_in_same_transaction(agent_db) -> None:
    db, agent_id = agent_db
    guard = CostGuard(db)
    reservation_id = uuid.uuid4().hex

    assert await guard.reserve(agent_id, 0.4, reservation_id) is True
    await db.record_usage(usage_event(agent_id, 0.25), reservation_id=reservation_id)

    assert await reservation_count(db, agent_id) == 0
    assert await db.monthly_spend_inr(agent_id) == pytest.approx(0.25)
    assert await guard.reserve(agent_id, 0.7, uuid.uuid4().hex) is True


async def test_stale_reservation_is_reclaimed(agent_db) -> None:
    db, agent_id = agent_db
    stale_id = uuid.uuid4().hex
    assert db.pool is not None
    async with db.pool.acquire() as conn:
        await conn.execute(
            "INSERT INTO budget_reservations (id, agent_id, amount_inr, created_at)"
            " VALUES ($1, $2, $3, now() - interval '1 hour')",
            stale_id,
            agent_id,
            0.9,
        )

    assert await reservation_count(db, agent_id) == 1
    assert await db.expire_stale_reservations() == 1
    assert await reservation_count(db, agent_id) == 0

    guard = CostGuard(db)
    assert await guard.reserve(agent_id, 0.9, uuid.uuid4().hex) is True


async def test_no_hard_limit_does_not_create_reservation(agent_db) -> None:
    db, agent_id = agent_db
    await db.upsert_agent(
        agent_id=agent_id,
        display_name="reservation test",
        budget_inr=1.0,
        alert_thresholds=[0.5, 0.8, 0.95],
        hard_limit=False,
        fallback_model=None,
    )
    guard = CostGuard(db)

    assert await guard.reserve(agent_id, 99.0, uuid.uuid4().hex) is True
    assert await reservation_count(db, agent_id) == 0


async def test_key_hard_limit_is_independent_of_agent_and_other_keys(key_db) -> None:
    db, agent_id, (first, second, unlimited) = key_db
    guard = CostGuard(db)

    assert await guard.reserve(agent_id, 0.4, uuid.uuid4().hex, key_id=first) is True
    assert await guard.reserve(agent_id, 0.4, uuid.uuid4().hex, key_id=first) is False
    # A second key has its own budget, and a key without a budget is unmetered.
    assert await guard.reserve(agent_id, 0.4, uuid.uuid4().hex, key_id=second) is True
    assert await guard.reserve(agent_id, 99.0, uuid.uuid4().hex, key_id=unlimited) is True
    assert await reservation_count(db, agent_id, first) == 1
    assert await reservation_count(db, agent_id, second) == 1
    assert await reservation_count(db, agent_id, unlimited) == 0


async def test_concurrent_key_reservations_cannot_double_spend(key_db) -> None:
    db, agent_id, (first, _, _) = key_db
    guard = CostGuard(db)
    ids = [uuid.uuid4().hex, uuid.uuid4().hex]

    results = await asyncio.gather(
        *(guard.reserve(agent_id, 0.3, rid, key_id=first) for rid in ids)
    )

    assert sorted(results) == [False, True]
    assert await reservation_count(db, agent_id, first) == 1


async def test_key_usage_is_attributed_and_releases_reservation(key_db) -> None:
    db, agent_id, (first, _, _) = key_db
    guard = CostGuard(db)
    reservation_id = uuid.uuid4().hex

    assert await guard.reserve(agent_id, 0.4, reservation_id, key_id=first) is True
    event = usage_event(agent_id, 0.25)
    event["key_id"] = first
    await db.record_usage(event, reservation_id=reservation_id)

    assert await reservation_count(db, agent_id, first) == 0
    assert await db.monthly_spend_inr(key_id=first) == pytest.approx(0.25)
    assert await db.monthly_spend_inr(agent_id) == pytest.approx(0.25)
    assert await guard.reserve(agent_id, 0.2, uuid.uuid4().hex, key_id=first) is True


async def test_key_budget_verdict_identifies_exhausted_scope(key_db) -> None:
    db, agent_id, (first, second, _) = key_db
    event = usage_event(agent_id, 0.5)
    event["key_id"] = first
    await db.record_usage(event)
    guard = CostGuard(db)

    blocked = await guard.evaluate(agent_id, key_id=first)
    assert blocked.status == "blocked"
    assert blocked.scope == "key"
    assert blocked.key_id == first
    assert blocked.budget_inr == pytest.approx(0.5)

    unaffected = await guard.evaluate(agent_id, key_id=second)
    assert unaffected.status != "blocked"
    assert unaffected.scope == "agent"


async def test_init_migrates_legacy_schema_without_key_columns() -> None:
    """A deployed DB created before per-key budgets must boot without manual DDL."""
    assert DSN is not None
    database = Database(DSN, min_size=1, max_size=2)
    await database.init()
    assert database.pool is not None
    async with database.pool.acquire() as conn:
        await conn.execute("ALTER TABLE usage_events DROP COLUMN IF EXISTS key_id CASCADE")
        await conn.execute(
            "ALTER TABLE budget_reservations DROP COLUMN IF EXISTS key_id CASCADE"
        )
        await conn.execute(
            "ALTER TABLE virtual_keys DROP COLUMN IF EXISTS monthly_budget_inr CASCADE"
        )
        await conn.execute(
            "ALTER TABLE virtual_keys DROP COLUMN IF EXISTS hard_limit CASCADE"
        )
    await database.close()

    migrated = Database(DSN, min_size=1, max_size=2)
    try:
        await migrated.init()
        assert migrated.pool is not None
        async with migrated.pool.acquire() as conn:
            usage_columns = {
                row["column_name"]
                for row in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'usage_events'"
                )
            }
            key_columns = {
                row["column_name"]
                for row in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns"
                    " WHERE table_name = 'virtual_keys'"
                )
            }
            indexes = {
                row["indexname"]
                for row in await conn.fetch(
                    "SELECT indexname FROM pg_indexes WHERE indexname IN"
                    " ('idx_usage_events_key', 'idx_budget_reservations_key')"
                )
            }
        assert {"key_id", "pii_redactions", "schema_requested", "schema_passed"} <= usage_columns
        assert {"monthly_budget_inr", "hard_limit"} <= key_columns
        assert indexes == {"idx_usage_events_key", "idx_budget_reservations_key"}
    finally:
        await migrated.close()

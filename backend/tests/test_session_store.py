from __future__ import annotations

import pytest
from bank_backend.session_store import AccountRef, SessionAccessError, SessionStore, SharedState

pytestmark = pytest.mark.anyio

SESSION = "session-0001"


@pytest.fixture
def store(redis) -> SessionStore:
    return SessionStore(redis, ttl_seconds=120, max_messages=4)


async def test_new_session_starts_empty(store: SessionStore) -> None:
    await store.claim(SESSION, "cust_001")
    assert await store.history(SESSION) == []
    assert await store.shared_state(SESSION) == SharedState()


async def test_turns_are_stored_in_order_and_trimmed_to_whole_pairs(store: SessionStore) -> None:
    await store.claim(SESSION, "cust_001")
    for n in range(3):
        await store.save_turn(SESSION, "cust_001", f"question {n}", f"answer {n}", SharedState())
    history = await store.history(SESSION)
    assert [m.content for m in history] == ["question 1", "answer 1", "question 2", "answer 2"]
    assert history[0].role == "user"


async def test_shared_state_round_trips(store: SessionStore) -> None:
    await store.claim(SESSION, "cust_001")
    state = SharedState(
        known_accounts=[AccountRef(account_id="acc_001_chk", account_type="checking")], last_account_id="acc_001_chk"
    )
    await store.save_turn(SESSION, "cust_001", "q", "a", state)
    assert await store.shared_state(SESSION) == state


async def test_every_key_expires_after_the_configured_ttl(store: SessionStore, redis) -> None:
    await store.claim(SESSION, "cust_001")
    await store.save_turn(SESSION, "cust_001", "q", "a", SharedState())
    keys = [key async for key in redis.scan_iter(f"chat:session:{SESSION}:*")]
    assert len(keys) == 3
    for key in keys:
        assert 0 < await redis.ttl(key) <= 120


async def test_session_is_bound_to_its_first_customer(store: SessionStore) -> None:
    await store.claim(SESSION, "cust_001")
    await store.claim(SESSION, "cust_001")  # same customer may continue
    with pytest.raises(SessionAccessError):
        await store.claim(SESSION, "cust_002")


@pytest.mark.parametrize("session_id", ["short", "has spaces in it", "../../etc/passwd", "x" * 65, ""])
async def test_malformed_session_ids_are_refused(store: SessionStore, session_id: str) -> None:
    with pytest.raises(SessionAccessError):
        await store.claim(session_id, "cust_001")


async def test_lapsed_owner_cannot_be_overwritten_by_save_turn(store: SessionStore, redis) -> None:
    await store.claim(SESSION, "cust_001")
    await redis.delete(f"chat:session:{SESSION}:owner")
    await store.claim(SESSION, "cust_002")
    with pytest.raises(SessionAccessError):
        await store.save_turn(SESSION, "cust_001", "q", "a", SharedState())
    assert await store.history(SESSION) == []


async def test_save_turn_restores_a_lapsed_owner_key(store: SessionStore, redis) -> None:
    await store.claim(SESSION, "cust_001")
    await redis.delete(f"chat:session:{SESSION}:owner")
    await store.save_turn(SESSION, "cust_001", "q", "a", SharedState())
    with pytest.raises(SessionAccessError):
        await store.claim(SESSION, "cust_002")

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError

from webcaldav.app import app, lifespan
from webcaldav.config import settings
from webcaldav.db import get_session_factory
from webcaldav.header_auth import get_or_create_header_user


@pytest.fixture
def header_auth_enabled():
    old_enabled = settings.header_authentication
    old_secret = settings.header_auth_secret
    settings.header_authentication = True
    settings.header_auth_secret = "test-secret"
    try:
        yield
    finally:
        settings.header_authentication = old_enabled
        settings.header_auth_secret = old_secret


@pytest.mark.asyncio
async def test_header_auth_requires_secret() -> None:
    old_enabled = settings.header_authentication
    old_secret = settings.header_auth_secret
    try:
        settings.header_authentication = True
        settings.header_auth_secret = None
        with pytest.raises(RuntimeError, match="HEADER_AUTH_SECRET"):
            async with lifespan(app):
                pass
    finally:
        settings.header_authentication = old_enabled
        settings.header_auth_secret = old_secret


@pytest.mark.asyncio
async def test_header_login_disabled_returns_404(client: AsyncClient, db_engine) -> None:
    r = await client.post("/auth/header-login", headers={"Remote-User": "alice@example.com"})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_header_login_missing_header_returns_401(
    client: AsyncClient, db_engine, header_auth_enabled
) -> None:
    r = await client.post("/auth/header-login")
    assert r.status_code == 401


@pytest.mark.asyncio
async def test_header_login_auto_provisions_and_authenticates(
    client: AsyncClient, db_engine, header_auth_enabled
) -> None:
    r = await client.post("/auth/header-login", headers={"Remote-User": "alice@example.com"})
    assert r.status_code == 200
    assert "session_id" in r.cookies

    r2 = await client.get("/settings")
    assert r2.status_code == 200


@pytest.mark.asyncio
async def test_root_authenticates_via_header_with_no_cookie(
    client: AsyncClient, db_engine, header_auth_enabled
) -> None:
    r = await client.get("/", headers={"Remote-User": "bob@example.com"})
    assert r.status_code == 200
    assert "bob@example.com" in r.text
    assert "session_id" in r.cookies


@pytest.mark.asyncio
async def test_root_falls_through_to_header_auth_on_stale_cookie(
    client: AsyncClient, db_engine, header_auth_enabled
) -> None:
    # A cookie that was never issued by this process (e.g. idle-timeout expiry,
    # or the in-memory session store was wiped by a restart) must not block
    # header auth from running.
    client.cookies.set("session_id", "not-a-real-session-id")
    r = await client.get("/", headers={"Remote-User": "carol@example.com"})
    assert r.status_code == 200
    assert "carol@example.com" in r.text


@pytest.mark.asyncio
async def test_header_login_rate_limited(
    client: AsyncClient, db_engine, header_auth_enabled, rate_limiter
) -> None:
    for _ in range(5):  # conftest's rate_limiter fixture: max_attempts=5
        rate_limiter.record("127.0.0.1")  # httpx ASGITransport's default scope["client"]
    r = await client.post("/auth/header-login", headers={"Remote-User": "dave@example.com"})
    assert r.status_code == 429
    assert "Retry-After" in r.headers


@pytest.mark.asyncio
async def test_get_or_create_header_user_concurrent_insert_resolves_to_existing(
    db_engine, header_auth_enabled
) -> None:
    """Simulates two concurrent first-hits for the same principal: the loser's
    INSERT raises IntegrityError and must resolve to the row the winner just
    committed, not propagate the error."""
    async with get_session_factory()() as winner_db:
        winner_user, winner_created = await get_or_create_header_user(
            "race@example.com", winner_db
        )
    assert winner_created is True

    async with get_session_factory()() as loser_db:
        real_commit = loser_db.commit

        async def failing_commit():
            raise IntegrityError("UNIQUE constraint failed", None, None)

        loser_db.commit = failing_commit
        loser_user, loser_created = await get_or_create_header_user("race@example.com", loser_db)
        loser_db.commit = real_commit

    assert loser_created is False
    assert loser_user.id == winner_user.id

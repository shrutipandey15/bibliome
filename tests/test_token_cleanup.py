"""Expired refresh tokens are cleaned on a schedule (fix brief 2, #42).

Fake clock and fake sleep: nothing here waits.

Only EXPIRED rows go. A revoked token that hasn't expired is how a replayed,
stolen refresh token is recognised (auth_service.validate_refresh_token revokes
the whole family when it sees one); deleting it would turn that replay into a
plain 401 and leave the thief's newer tokens alive.
"""

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.services import background

pytestmark = pytest.mark.asyncio

T0 = datetime.now(timezone.utc)   # the admin button runs on the real clock
HOUR = timedelta(hours=1)


async def _seed(db):
    user = User(email="tokens@example.com", username="tokens", handle="tokens", password_hash="x")
    db.add(user)
    await db.flush()
    rows = {
        "expired": dict(expires_at=T0 - HOUR),
        "expires_soon": dict(expires_at=T0 + 3 * HOUR),
        "revoked_valid": dict(expires_at=T0 + timedelta(days=20), is_revoked=True),
        "revoked_expired": dict(expires_at=T0 - HOUR, is_revoked=True),
        "live": dict(expires_at=T0 + timedelta(days=20)),
    }
    for name, kw in rows.items():
        db.add(RefreshToken(user_id=user.id, token=f"{name}-{uuid.uuid4()}", **kw))
    await db.commit()


async def _left(db):
    db.expire_all()
    names = (await db.execute(select(RefreshToken.token))).scalars().all()
    return sorted(n.split("-")[0] for n in names)


async def test_the_scheduled_cleanup_deletes_only_expired_tokens(db):
    await _seed(db)
    clock = {"now": T0}
    sleeps = []

    async def fake_sleep(seconds):
        if len(sleeps) == 2:
            raise asyncio.CancelledError
        sleeps.append(seconds)
        clock["now"] += timedelta(seconds=seconds)

    with pytest.raises(asyncio.CancelledError):
        await background.clean_expired_tokens_forever(
            interval=6 * 3600, sleep=fake_sleep, now=lambda: clock["now"])

    assert sleeps == [6 * 3600, 6 * 3600]          # it waits first, then runs, on its interval
    assert await _left(db) == ["live", "revoked_valid"]


async def test_a_failing_run_does_not_stop_the_schedule(db, monkeypatch):
    runs = []

    async def broken(_db, _now):
        runs.append(1)
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(background, "delete_expired_refresh_tokens", broken)
    calls = 0

    async def fake_sleep(_):
        nonlocal calls
        calls += 1
        if calls > 3:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await background.clean_expired_tokens_forever(interval=1, sleep=fake_sleep, now=lambda: T0)
    assert len(runs) == 3


async def test_the_admin_button_keeps_revoked_tokens_too(client, db):
    """The manual cleanup is the same deletion, so it can't undo reuse detection either."""
    await _seed(db)
    from sqlalchemy import update
    await client.post("/api/auth/register", json={
        "email": "tokadmin@example.com", "username": "tokadmin", "password": "hunter2pass"})
    await db.execute(update(User).where(User.username == "tokadmin").values(is_admin=True))
    await db.commit()
    r = await client.post("/api/auth/login", json={"email": "tokadmin@example.com", "password": "hunter2pass"})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert (await client.get("/api/admin/dashboard", headers=h)).json()["expired_refresh_tokens"] == 2
    assert (await client.post("/api/admin/cleanup-tokens", headers=h)).json()["deleted"] == 2
    left = await _left(db)
    assert "revoked_valid" in left and "expired" not in left and "revoked_expired" not in left

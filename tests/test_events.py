"""First-party usage events (handoff E): the allowlist, the events the server
records itself, the admin funnel, account deletion and retention."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.models.event import Event
from app.models.user import User
from app.services import event_service

pytestmark = pytest.mark.asyncio


async def _user(client, name):
    await client.post("/api/auth/register", json={
        "email": f"{name}@example.com", "username": name, "password": "hunter2pass"})
    r = await client.post("/api/auth/login", json={"email": f"{name}@example.com", "password": "hunter2pass"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _uid(db, name):
    return (await db.execute(select(User.id).where(User.username == name))).scalar_one()


async def _events(db, uid):
    db.expire_all()
    return [(n, p) for n, p in (await db.execute(
        select(Event.name, Event.props).where(Event.user_id == uid).order_by(Event.created_at))).all()]


def test_props_are_allowlisted():
    assert event_service.clean_props("book_saved", {"has_feelings": True, "book_count": 2})
    for name, props in [("nope", {}), ("book_saved", {"title": "x"}),
                        ("book_saved", {"book_count": "2"}), ("book_saved", {"has_feelings": 1}),
                        ("digest_opened", {"source": "email"}),
                        ("digest_section_tapped", {"section": "x" * 31})]:
        with pytest.raises(ValueError):
            event_service.clean_props(name, props)


async def test_the_server_records_signup_saves_and_feelings(client, db):
    h = await _user(client, "ev1")
    uid = await _uid(db, "ev1")
    await client.post("/api/entries", json={"title": "Bare"}, headers=h)
    r = await client.post("/api/entries", json={
        "title": "Felt", "emotions": [{"emotion_id": "grief", "strength": 8}]}, headers=h)
    eid = r.json()["id"]
    await client.put(f"/api/entries/{eid}", json={"notes": "private words"}, headers=h)   # no feeling change
    await client.put(f"/api/entries/{eid}", json={"emotions": [
        {"emotion_id": "grief", "strength": 8}, {"emotion_id": "awe", "strength": 5}]}, headers=h)
    await client.post("/api/entries/tbr", json={"title": "Later"}, headers=h)

    ev = await _events(db, uid)
    assert ev == [
        ("signup_completed", {}),
        ("book_saved", {"has_feelings": False, "book_count": 1}),
        ("book_saved", {"has_feelings": True, "book_count": 2}),
        ("feeling_added", {"count": 1}),
        ("feeling_added", {"count": 1}),
        ("book_saved", {"has_feelings": False, "book_count": 2}),   # TBR isn't an opened book
    ]
    assert "private words" not in str(ev)


async def test_client_events_take_only_their_names(client, db):
    h = await _user(client, "ev2")
    uid = await _uid(db, "ev2")
    for name in ("dna_opened", "book_page_opened", "journal_unlocked"):
        assert (await client.post("/api/events", json={"name": name}, headers=h)).status_code == 204
    # Server-side names and unknown names are refused; extra fields are ignored, never stored.
    assert (await client.post("/api/events", json={"name": "signup_completed"}, headers=h)).status_code == 422
    assert (await client.post("/api/events", json={"name": "whatever"}, headers=h)).status_code == 422
    await client.post("/api/events", json={"name": "journal_unlocked", "text": "secret"}, headers=h)
    assert (await client.post("/api/events", json={"name": "dna_opened"})).status_code in (401, 403)
    ev = await _events(db, uid)
    assert [n for n, _ in ev][1:] == ["dna_opened", "book_page_opened", "journal_unlocked", "journal_unlocked"]
    assert all(p == {} for n, p in ev)


async def test_first_dna_is_recorded_once(client, db):
    from app.services import dna_service
    h = await _user(client, "dnaev")
    uid = await _uid(db, "dnaev")
    emos = ["grief", "awe", "grief", "tenderness", "grief", "dread", "awe", "grief"]
    for i, e in enumerate(emos):
        await client.post("/api/entries", json={"title": f"D{i}", "intensity": 7, "status": "finished",
                                                "emotions": [{"emotion_id": e, "strength": 8}]}, headers=h)
    db.expire_all()
    user = await db.get(User, uid)
    for _ in range(2):
        await dna_service.compute_and_cache(db, user)
    await db.commit()
    assert user.dna_seen_archetype                      # this shelf does get a type
    firsts = [p for n, p in await _events(db, uid) if n == "dna_first_shown"]
    assert len(firsts) == 1 and firsts[0]["book_count"] >= 5


async def test_funnel_counts_each_step(client, db):
    now = datetime.now(timezone.utc)
    async def reader(name, books, felt, week2):
        h = await _user(client, name)
        for i in range(books):
            emo = [{"emotion_id": "grief", "strength": 6}] if i < felt else []
            await client.post("/api/entries", json={"title": f"{name}{i}", "emotions": emo}, headers=h)
        uid = await _uid(db, name)
        signed = now - timedelta(days=20)
        await db.execute(update(User).where(User.id == uid).values(created_at=signed))
        await db.execute(update(Event).where(Event.user_id == uid).values(created_at=signed))
        if week2:
            db.add(Event(user_id=uid, name="dna_opened", props={}, created_at=signed + timedelta(days=9)))
        await db.commit()

    await reader("funa", 0, 0, False)
    await reader("funb", 1, 0, True)
    await reader("func", 3, 1, False)
    await reader("fund", 6, 5, True)
    steps = {s["key"]: s["count"] for s in (await event_service.funnel(db))["steps"]}
    assert steps == {"signed_up": 4, "one_book": 3, "three_books": 2, "dna": 1, "week2": 2}
    month = (now - timedelta(days=20)).strftime("%Y-%m")
    assert (await event_service.funnel(db, month))["steps"][0]["count"] == 4
    assert (await event_service.funnel(db, "2001-01"))["steps"][0]["count"] == 0


async def test_admin_sees_aggregates_only(client, db):
    h = await _user(client, "evadmin")
    await db.execute(update(User).where(User.username == "evadmin").values(is_admin=True))
    await db.commit()
    await client.post("/api/events", json={"name": "dna_opened"}, headers=h)
    r = (await client.get("/api/admin/events", headers=h)).json()
    assert [s["key"] for s in r["funnel"]["steps"]][0] == "signed_up"
    row = next(e for e in r["events"] if e["name"] == "dna_opened")
    assert row == {"name": "dna_opened", "count": 1, "readers": 1}
    assert (await client.get("/api/admin/events?month=bad", headers=h)).status_code == 422
    other = await _user(client, "evnot")
    assert (await client.get("/api/admin/events", headers=other)).status_code == 403


async def test_events_go_with_the_account_and_after_13_months(client, db):
    await _user(client, "evgone")
    uid = await _uid(db, "evgone")
    now = datetime.now(timezone.utc)
    db.add(Event(user_id=uid, name="dna_opened", props={}, created_at=now - timedelta(days=400)))
    await db.commit()
    assert await event_service.delete_old(db, now) == 1
    assert [n for n, _ in await _events(db, uid)] == ["signup_completed"]
    await db.delete(await db.get(User, uid))
    await db.commit()
    assert (await db.execute(select(Event).where(Event.user_id == uid))).first() is None


async def test_first_week_figures(client, db):
    """G: a book on day one, an import, and DNA seen within 7 days of sign-up."""
    h = await _user(client, "fwa")
    await client.post("/api/entries", json={"title": "Day one book"}, headers=h)   # made now = day one
    uid = await _uid(db, "fwa")
    signed = datetime.now(timezone.utc) - timedelta(hours=2)
    await db.execute(update(User).where(User.id == uid).values(created_at=signed))
    db.add(Event(user_id=uid, name="library_imported", props={"book_count": 3}, created_at=signed))
    db.add(Event(user_id=uid, name="dna_first_shown", props={"book_count": 5},
                 created_at=signed + timedelta(days=3)))
    h2 = await _user(client, "fwb")                       # late: book and DNA after the first week
    uid2 = await _uid(db, "fwb")
    late = datetime.now(timezone.utc) - timedelta(days=30)
    await client.post("/api/entries", json={"title": "Late book"}, headers=h2)
    await db.execute(update(User).where(User.id == uid2).values(created_at=late))
    db.add(Event(user_id=uid2, name="dna_first_shown", props={"book_count": 5}, created_at=late + timedelta(days=9)))
    await db.commit()
    week = {s["key"]: s["count"] for s in (await event_service.funnel(db))["first_week"]}
    assert week == {"day_one_book": 1, "imported": 1, "dna_in_week": 1}

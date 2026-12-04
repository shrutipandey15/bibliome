"""The Mirror's weekly memory (fix brief #3 and #26).

- It names feelings by the vocabulary's words ("heartbreak"), never a slug or a
  retired label ("Grief").
- It is never served stale: tagging catharsis must retire "you have not tagged
  catharsis since" on the next read, not next week.
- "a few months ago ago".
"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.services.insight_service import generate_weekly_memory

pytestmark = pytest.mark.asyncio

NOW = datetime.now(timezone.utc)


def _entry(title, days_ago, tags, *, touched_days_ago=None):
    read_on = (NOW - timedelta(days=days_ago)).date()
    touched = NOW - timedelta(days=days_ago if touched_days_ago is None else touched_days_ago)
    return SimpleNamespace(
        id=title, title=title, finished_at=read_on, created_at=touched, updated_at=touched,
        emotions=[SimpleNamespace(emotion_id=slug, strength=s) for slug, s in tags],
    )


def test_memory_names_feelings_in_the_current_vocabulary():
    memory = generate_weekly_memory([_entry("Rhythm of War", 100, [("grief", 9)])])
    assert memory is not None
    assert "Grief" not in memory and "Catharsis" not in memory
    assert "heartbreak" in memory and "catharsis" in memory


def test_period_phrase_is_not_doubled():
    memory = generate_weekly_memory([_entry("Rhythm of War", 110, [("grief", 9)])])
    assert "ago ago" not in memory
    assert "a few months ago" in memory


def test_catharsis_tagged_after_the_grief_book_retires_the_line():
    """Tagged on a book read later — not 'since'."""
    shelf = [_entry("Rhythm of War", 100, [("grief", 9)]),
             _entry("Later Book", 10, [("catharsis", 8)])]
    assert generate_weekly_memory(shelf) is None


def test_catharsis_tagged_today_on_an_older_book_still_counts():
    """The brief's case: catharsis tagged on 2 Dec on a book read before the
    grief one. 'You have not tagged catharsis since' is about the tagging."""
    shelf = [_entry("Rhythm of War", 100, [("grief", 9)]),
             _entry("Old Favourite", 300, [("catharsis", 8)], touched_days_ago=0)]
    assert generate_weekly_memory(shelf) is None


async def _auth(client):
    await client.post("/api/auth/register", json={
        "email": "mem@example.com", "username": "memuser", "password": "hunter2pass",
    })
    r = await client.post("/api/auth/login", json={"email": "mem@example.com", "password": "hunter2pass"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def test_memory_is_not_served_stale_after_a_new_tag(client):
    h = await _auth(client)
    old = (date.today() - timedelta(days=100)).isoformat()
    for i, (title, slug) in enumerate([("Rhythm of War", "grief"), ("Filler A", "joy"), ("Filler B", "awe")]):
        r = await client.post("/api/entries", json={
            "title": title, "finished_at": old,
            "emotions": [{"emotion_id": slug, "strength": 9}],
        }, headers=h)
        assert r.status_code == 201, r.text
    first = (await client.get("/api/mirror/weekly-memory", headers=h)).json()["memory"]
    assert first and "catharsis" in first

    r = await client.post("/api/entries", json={
        "title": "Release", "emotions": [{"emotion_id": "catharsis", "strength": 8}],
    }, headers=h)
    assert r.status_code == 201
    second = (await client.get("/api/mirror/weekly-memory", headers=h)).json()["memory"]
    assert second is None or "catharsis" not in second

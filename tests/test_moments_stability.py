"""DNA Moments stay put when a same-day book is edited (fix brief 2, #33).

"A first" belongs to the book where a feeling first appeared, in reading order.
Books finished on the same day share a read date, so their order inside that day
has to come from something an edit can't change — or editing one of them hands
its moment to a neighbour (the same cause as the season flips in #4).
"""

from datetime import date, timedelta

import pytest

pytestmark = pytest.mark.asyncio


async def _user(client, name):
    await client.post("/api/auth/register", json={
        "email": f"{name}@example.com", "username": name, "password": "hunter2pass",
    })
    r = await client.post("/api/auth/login", json={"email": f"{name}@example.com", "password": "hunter2pass"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _payload(title, emotions, finished, **extra):
    # The shape EntryModal.handleSave sends on every save, new or edit.
    return {
        "title": title, "author": None, "cover_url": None, "isbn": None,
        "intensity": 8, "emotions": [{"emotion_id": e, "strength": 8} for e in emotions],
        "quote": None, "status": "finished", "started_at": None,
        "finished_at": finished.isoformat() if finished else None,
        "notes": None, "verdict": None, "verdict_reason": None,
        "other_feeling": None, "other_feeling_family": None, "felt_fine": False,
        "dnf_reason": None, "progress": None, **extra,
    }


def _firsts(body):
    return sorted((m["emotion"], m["entry_id"], m["date"])
                  for m in body["moments"] if m["kind"] == "first")


@pytest.mark.parametrize("dated", [True, False], ids=["same-finish-date", "undated"])
async def test_editing_a_same_day_book_moves_no_first(client, dated):
    h = await _user(client, f"moments{int(dated)}")
    today = date.today()
    for i in range(15):   # FIRST_BLIND_SPOT_BOOKS books without the new feelings
        r = await client.post("/api/entries", json=_payload(
            f"Before {i}", ["grief"], today - timedelta(days=60 - i)), headers=h)
        assert r.status_code in (200, 201), r.text

    day = today - timedelta(days=5) if dated else None
    same_day = {}
    # Each feeling first appears on one of these, and the next book repeats it:
    # whichever of two same-day books sorts first owns that feeling's first.
    for title, feelings in [("A", ["awe"]), ("B", ["awe", "swoon"]),
                            ("C", ["swoon", "joy"]), ("D", ["joy"])]:
        r = await client.post("/api/entries", json=_payload(title, feelings, day), headers=h)
        assert r.status_code in (200, 201), r.text
        same_day[title] = r.json()

    before = _firsts((await client.get("/api/dna/profile", headers=h)).json())
    owners = {e: eid for e, eid, _ in before}
    assert owners == {"awe": same_day["A"]["id"], "swoon": same_day["B"]["id"],
                      "joy": same_day["C"]["id"]}

    # Edits that change nothing about when or what was felt.
    for title, feelings in [("A", ["awe"]), ("B", ["awe", "swoon"]), ("C", ["swoon", "joy"])]:
        for change in ({"notes": "re-read the ending"}, {"title": f"{title} (edited)"},
                       {"intensity": 6, "emotions": [{"emotion_id": e, "strength": 6} for e in feelings]}):
            r = await client.put(f"/api/entries/{same_day[title]['id']}",
                                 json={**_payload(title, feelings, day), **change}, headers=h)
            assert r.status_code == 200, r.text
            after = _firsts((await client.get("/api/dna/profile", headers=h)).json())
            assert after == before, (title, change)


@pytest.mark.parametrize("edit", ["adds the feeling", "moves the finish date"])
async def test_a_first_stays_where_it_happened(client, edit):
    """The report: "A first: I did NOT see that coming" moved from The Spider to
    The Hero of Ages when Hero was edited; both were finished on 2 Dec."""
    h = await _user(client, "pinned" + edit.split()[0])
    today = date.today()
    for i in range(15):
        r = await client.post("/api/entries", json=_payload(
            f"Before {i}", ["grief"], today - timedelta(days=60 - i)), headers=h)
        assert r.status_code in (200, 201), r.text
    day = today - timedelta(days=3)
    # Hero is logged first, so it sorts first on their shared day.
    hero_day = day if edit == "adds the feeling" else day + timedelta(days=1)
    hero = (await client.post("/api/entries", json=_payload("Hero", ["awe"], hero_day), headers=h)).json()
    spider = (await client.post("/api/entries", json=_payload("Spider", ["shock"], day), headers=h)).json()

    def first_of(body, emotion):
        return [(m["entry_id"], m["date"]) for m in body["moments"]
                if m["kind"] == "first" and m["emotion"] == emotion]

    before = first_of((await client.get("/api/dna/profile", headers=h)).json(), "shock")
    assert before == [(spider["id"], day.isoformat())]

    change = (_payload("Hero", ["awe", "shock"], hero_day) if edit == "adds the feeling"
              else _payload("Hero", ["awe", "shock"], day))
    if edit == "moves the finish date":   # tag first, then correct the date
        r = await client.put(f"/api/entries/{hero['id']}",
                             json=_payload("Hero", ["awe", "shock"], hero_day), headers=h)
        assert r.status_code == 200
        await client.get("/api/dna/profile", headers=h)
    r = await client.put(f"/api/entries/{hero['id']}", json=change, headers=h)
    assert r.status_code == 200, r.text
    after = first_of((await client.get("/api/dna/profile", headers=h)).json(), "shock")
    assert after == before


def _sig(i, emotions, day):
    from datetime import datetime, timezone
    from app.services import dna_signals as sig
    return sig.entry_sig({"id": f"e{i}", "title": f"T{i}", "emotions": emotions, "intensity": 7,
                          "status": "finished", "finished_at": day,
                          "created_at": datetime(2026, 12, 1, tzinfo=timezone.utc).replace(minute=i % 60, hour=i // 60)})


def test_settle_rules():
    from app.services import dna_signals as sig
    d = date(2026, 12, 2)
    base = [_sig(i, ["grief"], d - timedelta(days=60 - i)) for i in range(15)]
    hero, spider, later = _sig(20, ["awe", "shock"], d), _sig(21, ["shock"], d), _sig(22, ["shock"], d + timedelta(days=1))
    shelf = base + [hero, spider, later]
    pinned = [{"kind": "first", "emotion": "shock", "gap": None, "entry_id": "e21"}]
    replay = sig.firsts(shelf)
    assert ("shock", "e20") in {(m["emotion"], m["entry_id"]) for m in replay}   # the replay moves it

    # Hero was edited to hold the feeling too: it may not take Spider's first.
    got = sig.settle_moments(replay, pinned, shelf)
    assert [(m["emotion"], m["entry_id"], m["date"]) for m in got if m["emotion"] == "shock"] == \
        [("shock", "e21", "2026-12-02")]
    assert ("awe", "e20") in {(m["emotion"], m["entry_id"]) for m in got}         # Hero's own first is added

    # Spider loses the feeling: its first is gone, and the book that now holds
    # the feeling first has it.
    spider2 = _sig(21, ["awe"], d)
    shelf2 = base + [hero, spider2, later]
    got = sig.settle_moments(sig.firsts(shelf2), pinned, shelf2)
    assert [(m["emotion"], m["entry_id"]) for m in got if m["emotion"] == "shock"] == [("shock", "e20")]

    # A deleted book takes its moment with it.
    assert sig.settle_moments([], pinned, base + [hero, later]) == []


async def test_first_computation_records_the_replay_as_history(client, db):
    """After migration 047 a reader has no record yet: the replay is kept as is."""
    from sqlalchemy import select
    from app.models.dna_moment import DNAMoment
    from app.models.user import User
    h = await _user(client, "seeded")
    today = date.today()
    for i in range(15):
        await client.post("/api/entries", json=_payload(f"Before {i}", ["grief"], today - timedelta(days=60 - i)), headers=h)
    await client.post("/api/entries", json=_payload("New", ["awe"], today - timedelta(days=2)), headers=h)
    user = (await db.execute(select(User).where(User.username == "seeded"))).scalar_one()
    body = (await client.get("/api/dna/profile", headers=h)).json()
    rows = (await db.execute(select(DNAMoment).where(DNAMoment.user_id == user.id))).scalars().all()
    assert {(r.kind, r.emotion) for r in rows} == {(m["kind"], m["emotion"]) for m in body["moments"]} == {("first", "awe")}

"""One shelf, one set of figures (fix brief #1, #2, and the end-to-end check).

Seeds a shelf shaped like the one the brief was written against — finished books
with feelings, finished books with none, a book set down with no reason, and a
To Read pile — then reads every backend surface that prints "how many books" or
"average intensity" and asserts they agree:

  - GET /entries           the shelf header, the stats row and the nav badge are
                           computed client-side from this list (the frontend test
                           `shelfFigures.test.js` pins that side to the same rule)
  - GET /dna/profile       DNA "The read" running head and the DNA card
  - GET /dna/stats         the Patterns ledger and the DNA head's average
  - GET /me/profile        /me's figures

Definitions (app/services/shelf_figures.py):
  books read        = entries the reader opened (any status but want_to_read)
  average intensity = mean intensity over books read that carry a feeling.
                      An untagged book has no intensity at all (NULL), so it is
                      never averaged in as a 5.
"""

import pytest

from app.services.shelf_figures import mean_to_tenth

pytestmark = pytest.mark.asyncio


async def _user(client, name):
    await client.post("/api/auth/register", json={
        "email": f"{name}@example.com", "username": name, "password": "hunter2pass",
    })
    r = await client.post("/api/auth/login", json={"email": f"{name}@example.com", "password": "hunter2pass"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


TAGGED = [  # (strength, emotion) — eight 10s, like the shelf in the brief
    (10, "grief"), (10, "thrill"), (10, "desire"), (10, "swoon"), (10, "shock"),
    (10, "longing"), (10, "awe"), (10, "catharsis"), (9, "comfort"), (9, "attachment"),
    (8, "dread"), (8, "recognition"), (7, "joy"), (7, "insight"), (6, "hope"),
    (5, "amusement"), (4, "haunted"),
]


async def _seed(client, h):
    for i, (s, emo) in enumerate(TAGGED):
        r = await client.post("/api/entries", json={
            "title": f"Tagged {i}", "status": "finished",
            # What the client sends: the strongest feeling's strength.
            "intensity": s, "emotions": [{"emotion_id": emo, "strength": s}],
        }, headers=h)
        assert r.status_code == 201, r.text
    for i in range(7):
        # Untagged finished books, posted exactly as the old client did:
        # with an invented intensity of 5.
        r = await client.post("/api/entries", json={
            "title": f"Untagged {i}", "status": "finished", "intensity": 5, "emotions": [],
        }, headers=h)
        assert r.status_code == 201, r.text
    # Untagged, and no intensity sent at all.
    r = await client.post("/api/entries", json={"title": "Bare", "status": "finished"}, headers=h)
    assert r.status_code == 201, r.text
    # Set down, no reason, no feelings.
    r = await client.post("/api/entries", json={"title": "Set Down", "status": "abandoned"}, headers=h)
    assert r.status_code == 201, r.text
    # The To Read pile.
    for i in range(14):
        r = await client.post("/api/entries/tbr", json={"title": f"Someday {i}"}, headers=h)
        assert r.status_code == 200, r.text


def _expected():
    strengths = [s for s, _ in TAGGED]
    books_read = len(TAGGED) + 7 + 1 + 1
    avg = mean_to_tenth(strengths)
    return books_read, avg


async def test_untagged_books_carry_no_intensity(client):
    """#1: an untagged book is not a 5/10."""
    h = await _user(client, "untagged")
    await _seed(client, h)
    r = await client.get("/api/entries", params={"limit": 100}, headers=h)
    entries = r.json()["entries"]
    untagged = [e for e in entries if not e["emotions"]]
    assert untagged, "seed should contain untagged books"
    assert all(e["intensity"] is None for e in untagged), \
        [(e["title"], e["intensity"]) for e in untagged]
    tagged = [e for e in entries if e["emotions"]]
    assert all(e["intensity"] == max(x["strength"] for x in e["emotions"]) for e in tagged)


async def test_every_surface_prints_the_same_figures(client):
    """#2 and the brief's end-to-end check."""
    h = await _user(client, "samefigures")
    await _seed(client, h)
    books_read, avg = _expected()

    entries = (await client.get("/api/entries", params={"limit": 100}, headers=h)).json()
    assert entries["total"] == books_read + 14   # the list itself is the whole shelf
    opened = [e for e in entries["entries"] if e["status"] != "want_to_read"]
    assert len(opened) == books_read

    dna = (await client.get("/api/dna/profile", headers=h)).json()
    assert dna["enough"] is True
    assert dna["book_count"] == books_read, "DNA 'The read'"
    assert dna["avg_intensity"] == avg, "DNA 'The read' average"
    assert dna["card"]["book_count"] == books_read, "DNA card"

    stats = (await client.get("/api/dna/stats", headers=h)).json()
    assert stats["total_books"] == books_read, "Patterns"
    assert stats["avg_intensity"] == avg, "Patterns average"

    patterns = (await client.get("/api/dna/patterns", headers=h)).json()
    assert patterns["stats"]["total_books"] == books_read
    assert patterns["heatmap"]["total_books"] == books_read

    me = (await client.get("/api/me/profile", headers=h)).json()
    assert me["book_count"] == books_read, "/me volumes"
    assert me["avg_intensity"] == avg, "/me average"


def test_average_rounds_halves_up_like_the_browser():
    """8.25 must print 8.3 on /me exactly as it does on the shelf (JS toFixed)."""
    assert mean_to_tenth([8, 8, 8, 9]) == 8.3
    assert mean_to_tenth([7, 8]) == 7.5


def test_most_intense_read_has_a_tie_rule():
    """#24: eight books at 10 — the pick is the most recently read, and says it tied."""
    from datetime import date, datetime, timezone

    from app.services.dna_engine import generate_stats

    def e(title, intensity, fin):
        return {"id": title, "title": title, "author": "A", "intensity": intensity, "status": "finished",
                "emotions": ["grief"] if intensity else [], "finished_at": fin,
                "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc)}
    entries = [e("Iron Flame", 10, date(2026, 3, 1)), e("Fourth Wing", 10, date(2026, 9, 1)),
               e("Quiet", 7, date(2026, 11, 1)), e("Untagged", None, date(2026, 12, 1))]
    hardest = generate_stats(entries)["highest_intensity_book"]
    assert hardest["title"] == "Fourth Wing"
    assert hardest["tied"] == 2


async def test_feelings_on_unread_books_are_not_registers_felt(client):
    """A To Read book can carry a feeling (the API takes one), but it was never
    read: it isn't a register felt, on /me or towards a milestone. The shelf
    strip already counted opened books only, so /me said 14/21 beside the
    shelf's 13/21 (found in the fix brief 2 flows)."""
    h = await _user(client, "unreadfeelings")
    nine = ["grief", "thrill", "desire", "swoon", "shock", "longing", "awe", "catharsis", "comfort"]
    for i, emo in enumerate(nine):
        r = await client.post("/api/entries", json={
            "title": f"Read {i}", "status": "finished", "emotions": [{"emotion_id": emo, "strength": 8}],
        }, headers=h)
        assert r.status_code == 201, r.text
    r = await client.post("/api/entries", json={
        "title": "Someday", "status": "want_to_read", "emotions": [{"emotion_id": "joy", "strength": 9}],
    }, headers=h)
    assert r.status_code == 201, r.text

    me = (await client.get("/api/me/profile", headers=h)).json()
    assert me["registers_felt"] == 9
    ms = {m["kind"]: m for m in me["milestones"]}
    assert ms["deep_range"]["achieved"] is False, "the tenth feeling is on a book not yet read"

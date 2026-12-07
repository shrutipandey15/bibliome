"""The book page (read mode): GET /api/entries/{id}/view, reads, the reread
comparison, Echo ↔ entry links and firsts per read (bibliome-read-mode-spec.md)."""

import uuid
from datetime import date, timedelta

import pytest

from app.services.book_view import TAKEAWAY_NOUN, diff_reads, takeaway
from app.services.echo_service import entry_matches, match_entry

pytestmark = pytest.mark.asyncio


async def _user(client, name):
    await client.post("/api/auth/register", json={
        "email": f"{name}@example.com", "username": name, "password": "hunter2pass",
    })
    r = await client.post("/api/auth/login", json={"email": f"{name}@example.com", "password": "hunter2pass"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def _feel(**strengths):
    return [{"emotion_id": k, "strength": v} for k, v in strengths.items()]


async def _entry(client, h, **body):
    r = await client.post("/api/entries", json={"title": "A Book", "emotions": [], **body}, headers=h)
    assert r.status_code == 201, r.text
    return r.json()


async def _view(client, h, entry_id, read=None):
    q = f"?read={read}" if read else ""
    return await client.get(f"/api/entries/{entry_id}/view{q}", headers=h)


# ── Who can open it ──

async def test_only_the_owner_can_open_an_entry(client):
    owner = await _user(client, "bvowner")
    other = await _user(client, "bvother")
    e = await _entry(client, owner, title="1984")

    assert (await _view(client, owner, e["id"])).status_code == 200
    # Another reader: 404, exactly as for an id that doesn't exist.
    assert (await _view(client, other, e["id"])).status_code == 404
    assert (await _view(client, other, str(uuid.uuid4()))).status_code == 404
    # No reader: the same answer for a real id and a made-up one, so nothing leaks.
    real = await client.get(f"/api/entries/{e['id']}/view")
    fake = await client.get(f"/api/entries/{uuid.uuid4()}/view")
    assert real.status_code == fake.status_code and real.status_code in (401, 403)
    assert real.json() == fake.json()


# ── Payload per status ──

async def test_a_full_finished_entry(client):
    h = await _user(client, "bvfull")
    e = await _entry(client, h, title="1984", author="George Orwell", status="finished",
                     finished_at="2026-12-02", verdict="loved", quote="Ignorance is strength.",
                     notes="Line one.\n\nLine two.",
                     emotions=_feel(insight=9, haunted=9, grief=7))
    body = (await _view(client, h, e["id"])).json()
    assert body["entry"]["title"] == "1984" and body["entry"]["status"] == "finished"
    assert body["read_count"] == 1 and body["selected_read"] == 1 and body["diff"] is None
    (read,) = body["reads"]
    assert read["land"] == "loved" and read["finished_at"] == "2026-12-02"
    assert read["line"] == "Ignorance is strength." and read["line_from_read"] is None
    assert read["notes"] == "Line one.\n\nLine two."
    # Strongest first; a tie keeps the picker's order (haunted before insight).
    assert [(f["slug"], f["intensity"]) for f in read["feelings"]] == \
        [("haunted", 9), ("insight", 9), ("grief", 7)]
    grief = read["feelings"][2]
    assert (grief["phrase"], grief["family_phrase"], grief["name"]) == \
        ("it broke my heart", "it broke me", "heartbreak")


async def test_to_read_never_shows_an_intensity(client):
    h = await _user(client, "bvtbr")
    e = await _entry(client, h, status="want_to_read", emotions=_feel(awe=9))
    body = (await _view(client, h, e["id"])).json()
    assert body["entry"]["status"] == "want_to_read"
    assert body["read_count"] == 0
    assert body["reads"][0]["feelings"] == []


async def test_reading_and_paused_show_what_is_recorded(client):
    h = await _user(client, "bvopen")
    for status in ("reading", "paused"):
        e = await _entry(client, h, title=status, status=status, started_at="2026-11-01",
                         emotions=_feel(thrill=6))
        read = (await _view(client, h, e["id"])).json()["reads"][0]
        assert read["status"] == status and read["started_at"] == "2026-11-01"
        assert [f["slug"] for f in read["feelings"]] == ["thrill"]


async def test_set_down_is_dated_only_when_it_was_open(client):
    h = await _user(client, "bvsetdown")
    # Logged straight as set down: no date was given, none is invented.
    logged = await _entry(client, h, title="Logged", status="abandoned", dnf_reason="bored")
    read = (await _view(client, h, logged["id"])).json()["reads"][0]
    assert read["set_down_at"] is None and read["dnf_reason"] == "bored"

    # Put down while reading: that's today, and where they stopped is kept.
    e = await _entry(client, h, title="Open", status="reading")
    r = await client.put(f"/api/entries/{e['id']}", json={
        "status": "abandoned", "dnf_reason": "lost_me", "stopped_at": "p. 140"}, headers=h)
    assert r.status_code == 200, r.text
    read = (await _view(client, h, e["id"])).json()["reads"][0]
    assert read["set_down_at"] == date.today().isoformat() and read["stopped_at"] == "p. 140"

    # "Pick it back up" resumes the same read; it does not start a new one.
    r = await client.patch(f"/api/entries/{e['id']}/status", json={"status": "reading"}, headers=h)
    assert r.json()["status"] == "reading"
    body = (await _view(client, h, e["id"])).json()
    assert body["read_count"] == 1 and body["reads"][0]["set_down_at"] is None


# ── Rereads ──

async def _reread(client, h, entry_id):
    r = await client.patch(f"/api/entries/{entry_id}/status", json={"status": "reread"}, headers=h)
    assert r.status_code == 200, r.text
    return r.json()


async def test_reread_starts_read_two_and_leaves_read_one_alone(client):
    h = await _user(client, "bvreread")
    e = await _entry(client, h, title="The Hero of Ages", status="finished", finished_at="2026-12-01",
                     verdict="loved", quote="I am, unfortunately, the Hero of Ages.",
                     notes="crying headache", emotions=_feel(shock=10, catharsis=10, awe=9))
    shelf = await _reread(client, h, e["id"])
    # The shelf shows where you are now; the DNA still counts the finished read.
    assert shelf["status"] == "reading"
    assert {x["emotion_id"] for x in shelf["emotions"]} == {"shock", "catharsis", "awe"}
    assert shelf["finished_at"] == "2026-12-01"

    body = (await _view(client, h, e["id"])).json()
    assert [r["read_number"] for r in body["reads"]] == [2, 1]          # newest first
    assert body["selected_read"] == 2 and body["read_count"] == 2
    two, one = body["reads"]
    assert two["status"] == "reading" and two["feelings"] == [] and two["notes"] is None
    assert two["started_at"] == date.today().isoformat()
    # No line on Read 2 yet: Read 1's, labelled.
    assert (two["line"], two["line_from_read"]) == ("I am, unfortunately, the Hero of Ages.", 1)
    assert one["notes"] == "crying headache" and len(one["feelings"]) == 3
    assert body["diff"] is None                     # Read 2 hasn't hit any way yet

    # Editing Read 2 (the default) leaves Read 1 exactly as it was.
    r = await client.put(f"/api/entries/{e['id']}", json={
        "status": "finished", "finished_at": "2027-06-10", "notes": "second time",
        "emotions": _feel(awe=10, catharsis=9, recognition=8)}, headers=h)
    assert r.status_code == 200, r.text
    assert {x["emotion_id"] for x in r.json()["emotions"]} == {"awe", "catharsis", "recognition"}
    assert r.json()["finished_at"] == "2027-06-10"
    one_after = (await _view(client, h, e["id"], read=1)).json()
    assert one_after["selected_read"] == 1
    assert one_after["reads"][1] == one

    # Editing Read 1 by number leaves Read 2 and the counted copy alone.
    r = await client.put(f"/api/entries/{e['id']}", json={"read_number": 1, "notes": "fixed typo"},
                         headers=h)
    assert r.status_code == 200
    assert r.json()["notes"] == "second time"
    body = (await _view(client, h, e["id"])).json()
    assert body["reads"][0]["notes"] == "second time" and body["reads"][1]["notes"] == "fixed typo"

    # The comparison, Read 1 → Read 2.
    diff = body["diff"]
    assert (diff["from_read"], diff["to_read"]) == (1, 2)
    assert [(r["slug"], r["from"], r["to"], r["kind"]) for r in diff["rows"]] == [
        ("shock", 10, None, "gone"), ("recognition", None, 8, "new"),
        ("catharsis", 10, 9, "changed"), ("awe", 9, 10, "changed")]
    assert diff["takeaway"] == "The shock is gone. Recognition arrived."


async def test_a_read_that_does_not_exist_is_404(client):
    h = await _user(client, "bvnoread")
    e = await _entry(client, h)
    assert (await _view(client, h, e["id"], read=9)).status_code == 404
    r = await client.put(f"/api/entries/{e['id']}", json={"read_number": 9, "notes": "x"}, headers=h)
    assert r.status_code == 404


async def test_rereading_an_unfinished_book_starts_no_new_read(client):
    h = await _user(client, "bvnotdone")
    e = await _entry(client, h, status="paused")
    assert (await _reread(client, h, e["id"]))["status"] == "reading"
    assert (await _view(client, h, e["id"])).json()["read_count"] == 1


async def test_the_entry_is_always_a_copy_of_its_counted_read(client, db):
    """book_entries / entry_emotions must equal the counted read (CURRENT_FIELDS
    from the newest) after every kind of write."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.models.book_entry import READ_FIELDS, BookEntry
    from app.services.entry_service import CURRENT_FIELDS, counted_read

    h = await _user(client, "bvcopy")
    e = await _entry(client, h, status="reading", emotions=_feel(dread=5), progress=40)
    eid = e["id"]
    steps = [
        ("put", {"progress": 60, "notes": "n"}),
        ("finish", {"start_emotion_slug": "dread", "middle_emotion_slug": "shock",
                    "end_emotion_slug": "catharsis", "thought": "", "intensity": 8}),
        ("status", {"status": "reread"}),
        ("put", {"emotions": _feel(joy=4), "verdict": "liked", "verdict_reason": "overhyped"}),
        ("put", {"read_number": 1, "quote": "a line"}),
        ("status", {"status": "abandoned"}),
        ("status", {"status": "reading"}),
        ("put", {"status": "finished", "finished_at": "2027-01-01"}),
    ]
    for kind, body in steps:
        if kind == "put":
            r = await client.put(f"/api/entries/{eid}", json=body, headers=h)
        elif kind == "finish":
            r = await client.post(f"/api/entries/{eid}/finish", json=body, headers=h)
        else:
            r = await client.patch(f"/api/entries/{eid}/status", json=body, headers=h)
        assert r.status_code == 200, (kind, body, r.text)

        db.expire_all()
        entry = (await db.execute(select(BookEntry).options(
            selectinload(BookEntry.emotions), selectinload(BookEntry.reads))
            .where(BookEntry.id == uuid.UUID(eid)))).scalar_one()
        counted, current = counted_read(entry.reads), entry.reads[-1]
        for f in READ_FIELDS:
            want = getattr(current if f in CURRENT_FIELDS else counted, f)
            assert getattr(entry, f) == want, (kind, body, f)
        assert {(x.emotion_id, x.strength) for x in entry.emotions} == \
            {(x.emotion_id, x.strength) for x in counted.emotions}, (kind, body)

    # Read 2 finished last: it is the one that counts now.
    assert entry.reads[-1].read_number == 2 and counted is entry.reads[-1]
    # Read 1 kept its own finish, untouched by everything after the reread.
    assert entry.reads[0].status == "finished" and entry.reads[0].quote == "a line"


# ── "How it hit differently" ──

def test_takeaway_drop_and_rise():
    assert takeaway({"shock": 10, "awe": 5}, {"awe": 9}) == "The shock is gone. The wonder grew."
    assert takeaway({"shock": 10, "awe": 5}, {"shock": 6, "awe": 9}) == \
        "The shock faded. The wonder grew."
    assert takeaway({"shock": 10}, {"recognition": 8}) == "The shock is gone. Recognition arrived."


def test_takeaway_only_a_rise():
    assert takeaway({"amusement": 2}, {"amusement": 7}) == "Laughter grew this time."
    assert takeaway({"awe": 5}, {"awe": 5, "insight": 6}) == "Insight arrived this time."


def test_takeaway_only_a_drop():
    assert takeaway({"dread": 9}, {"dread": 4}) == "The dread faded."
    assert takeaway({"dread": 9, "awe": 5}, {"awe": 5}) == "The dread is gone."


def test_takeaway_no_big_change():
    assert takeaway({"awe": 9}, {"awe": 10}) == "It hit you the same way twice."
    # A feeling arriving faintly isn't a rise.
    assert takeaway({"awe": 9}, {"awe": 9, "joy": 2}) == "It hit you the same way twice."


def test_takeaway_ties_go_to_the_pickers_order():
    # grief and shock both gone from 8: grief comes first in the picker.
    assert takeaway({"grief": 8, "shock": 8}, {}) == "The heartbreak is gone."


def test_diff_rows_biggest_first_ties_in_pickers_order_and_capped():
    before = {"grief": 9, "catharsis": 9, "haunted": 9, "thrill": 2, "dread": 5, "shock": 5, "joy": 4}
    after = {"thrill": 9, "dread": 7, "shock": 7, "joy": 4, "awe": 1}
    rows = diff_reads(before, after)
    assert len(rows) == 5
    assert [(r["slug"], r["kind"]) for r in rows] == [
        ("grief", "gone"), ("catharsis", "gone"), ("haunted", "gone"),
        ("thrill", "changed"), ("dread", "changed")]
    assert all(r["slug"] != "joy" for r in diff_reads(before, after))   # unchanged: not a row


def test_every_feeling_has_a_noun():
    assert TAKEAWAY_NOUN["awe"] == "wonder" and TAKEAWAY_NOUN["catharsis"] == "release"


# ── Echo ↔ entry ──

def test_echo_matching_ignores_case_accents_and_a_leading_article():
    a, b, c = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    shelf = [(a, "The Hobbit", "J.R.R. Tolkien"), (b, "Cien años de soledad", "Gabriel García Márquez")]
    assert match_entry("hobbit", "j.r.r. tolkien", shelf) == a
    assert match_entry("THE HOBBIT", None, shelf) == a
    assert match_entry("Cien anos de soledad", "Gabriel Garcia Marquez", shelf) == b
    assert match_entry("The Hobbit", "Someone Else", shelf) is None
    # Shelved twice: ambiguous, never a guess.
    twice = shelf + [(c, "Hobbit", None)]
    assert match_entry("The Hobbit", None, twice) is None
    assert set(entry_matches("The Hobbit", None, twice)) == {a, c}


async def _echo(client, h, **body):
    r = await client.post("/api/echoes", json={"body": "it got me", **body}, headers=h)
    assert r.status_code in (200, 201), r.text
    return r.json()["echo"]


async def test_echoes_link_to_the_authors_own_entry(client, db):
    from app.models.echo import Echo

    h = await _user(client, "bvecho")
    other = await _user(client, "bvecho2")
    mine = await _entry(client, h, title="The Hobbit", author="J.R.R. Tolkien",
                        emotions=_feel(comfort=8))
    theirs = await _entry(client, other, title="The Hobbit", author="J.R.R. Tolkien")

    # Named by the composer.
    named = await _echo(client, h, book_title="The Hobbit", entry_id=mine["id"], primary_emotion="comfort")
    # Matched from the anchor alone.
    await _echo(client, h, book_title="hobbit", book_author="J.R.R. Tolkien")
    # Someone else's entry can't be named.
    r = await client.post("/api/echoes", json={"body": "x", "book_title": "The Hobbit",
                                               "entry_id": theirs["id"]}, headers=h)
    assert r.status_code == 400
    # Another reader's Echo about the same book never appears on my page.
    await _echo(client, other, book_title="The Hobbit")

    view = (await _view(client, h, mine["id"])).json()
    assert len(view["echoes"]) == 2
    newest, oldest = view["echoes"]
    assert oldest["id"] == named["id"] and oldest["read_number"] == 1
    assert oldest["reply_count"] == 0
    assert [t["slug"] for t in oldest["tags"]] == ["comfort"]

    # Deleting the entry keeps the public Echo.
    r = await client.delete(f"/api/entries/{mine['id']}", headers=h)
    assert r.status_code == 204
    db.expire_all()
    kept = await db.get(Echo, uuid.UUID(named["id"]))
    assert kept is not None and kept.entry_id is None


async def test_an_ambiguous_anchor_stays_unlinked(client, db):
    from app.models.echo import Echo

    h = await _user(client, "bvambig")
    await _entry(client, h, title="Dune")
    await _entry(client, h, title="Dune")              # shelved twice, deliberately
    e = await _echo(client, h, book_title="Dune")
    assert (await db.get(Echo, uuid.UUID(e["id"]))).entry_id is None


async def test_an_echo_on_a_reread_carries_its_read(client):
    h = await _user(client, "bvechoread")
    e = await _entry(client, h, title="Piranesi", status="finished")
    await _reread(client, h, e["id"])
    await _echo(client, h, book_title="Piranesi")
    view = (await _view(client, h, e["id"])).json()
    assert view["echoes"][0]["read_number"] == 2


# ── Firsts belong to the read they happened on ──

async def test_firsts_stay_on_their_read(client):
    h = await _user(client, "bvfirsts")
    today = date.today()
    for i in range(15):   # FIRST_BLIND_SPOT_BOOKS books before firsts are named
        await _entry(client, h, title=f"Before {i}", status="finished",
                     finished_at=(today - timedelta(days=90 - i)).isoformat(), emotions=_feel(grief=8))
    e = await _entry(client, h, title="1984", status="finished",
                     finished_at=(today - timedelta(days=20)).isoformat(),
                     emotions=_feel(insight=9, haunted=9))

    def firsts(profile):
        return {m["emotion"] for m in profile["moments"] if m["kind"] == "first" and m["entry_id"] == e["id"]}

    assert firsts((await client.get("/api/dna/profile", headers=h)).json()) == {"insight", "haunted"}
    v1 = (await _view(client, h, e["id"])).json()
    assert {f["slug"] for f in v1["firsts"]} == {"insight", "haunted"}
    assert all(f["read_number"] == 1 for f in v1["firsts"])

    # Read 2 brings back only one of them, and it now counts for the DNA.
    await _reread(client, h, e["id"])
    r = await client.put(f"/api/entries/{e['id']}", json={
        "status": "finished", "finished_at": today.isoformat(), "emotions": _feel(insight=6, joy=5)},
        headers=h)
    assert r.status_code == 200
    profile = (await client.get("/api/dna/profile", headers=h)).json()
    assert {"insight", "haunted"} <= firsts(profile)

    # Read 1 keeps both firsts. Read 2, the default view, still shows them, marked
    # as Read 1's: a reread must not hide the book's firsts (UI brief, 1984 bug).
    one = (await _view(client, h, e["id"], read=1)).json()
    assert {(f["slug"], f["read_number"]) for f in one["firsts"]} >= {("insight", 1), ("haunted", 1)}
    for two in ((await _view(client, h, e["id"], read=2)).json(), (await _view(client, h, e["id"])).json()):
        assert {(f["slug"], f["read_number"]) for f in two["firsts"]} >= {("insight", 1), ("haunted", 1)}

    # Editing Read 2 again doesn't move Read 1's firsts.
    await client.put(f"/api/entries/{e['id']}", json={"emotions": _feel(joy=7)}, headers=h)
    await client.get("/api/dna/profile", headers=h)
    one = (await _view(client, h, e["id"], read=1)).json()
    assert {(f["slug"], f["read_number"]) for f in one["firsts"]} >= {("insight", 1), ("haunted", 1)}


async def test_an_echos_entry_id_is_for_its_author_only(client):
    h = await _user(client, "bvidauthor")
    other = await _user(client, "bvidother")
    e = await _entry(client, h, title="Persuasion")
    made = await _echo(client, h, book_title="Persuasion")
    assert made["entry_id"] == e["id"]
    theirs = (await client.get("/api/echoes/feed", headers=other)).json()["echoes"]
    seen = [x for x in theirs if x["id"] == made["id"]]
    assert seen and seen[0]["entry_id"] is None
    mine = (await client.get("/api/echoes/feed?mine=true", headers=h)).json()["echoes"]
    assert [x["entry_id"] for x in mine if x["id"] == made["id"]] == [e["id"]]

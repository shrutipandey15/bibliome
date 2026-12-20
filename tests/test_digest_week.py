"""The digest's own week (H): what the reader did in the seven days the issue
covers comes first, told from templates filled with their data."""

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import digest_copy as copy
from app.services.digest_service import Book, build_digest, due_at, period_of, week_books

TODAY = date(2026, 12, 20)            # a Sunday; the week is Sun 13 – Sat 19 December
START = TODAY - timedelta(days=7)
ENOUGH = {"enough": True, "archetype": {"id": "grief_romantic", "name": "The Grief Romantic"},
          "profiles": {"current": {"grief": 0.5, "longing": 0.3, "awe": 0.2},
                       "enduring": {"grief": 0.5, "longing": 0.3, "awe": 0.2}},
          "leaning": {"id": "quiet_witness"}}
NOT_ENOUGH = {"enough": False, "needed": 5}


def _book(i, title, *, status="finished", finished=None, started=None, set_down=None,
          emotions=None, note=None, author=None, intensity=None, felt=None):
    made = datetime.combine(finished or started or set_down or TODAY - timedelta(days=200),
                            datetime.min.time(), tzinfo=timezone.utc)
    return Book(id=str(uuid.UUID(int=i)), title=title, status=status, created_at=made, author=author,
                finished_at=finished, note=note, emotions=emotions or {}, started_at=started,
                set_down_at=set_down, intensity=intensity, felt_at=felt)


def _shelf():
    """Mira's shelf: older books with notes, then a busy week."""
    older = [
        _book(1, "The Remains of the Day", finished=date(2025, 3, 14), emotions={"longing": 6},
              note="Stevens and the bannister.", author="Kazuo Ishiguro"),
        _book(2, "Piranesi", finished=date(2025, 7, 20), emotions={"awe": 9}, note="The House is kind."),
        _book(3, "Stoner", finished=date(2024, 12, 1), emotions={"grief": 6}),
        _book(4, "Beloved", finished=date(2025, 9, 9), emotions={"grief": 6, "dread": 6}),
        _book(5, "Atonement", finished=date(2025, 1, 2), emotions={"grief": 7}),
    ]
    week = [
        _book(10, "Klara and the Sun", finished=date(2026, 12, 15), emotions={"grief": 10, "attachment": 9},
              author="Kazuo Ishiguro", intensity=10),
        _book(11, "The Hobbit", finished=date(2026, 12, 17), emotions={"comfort": 6}),
        _book(12, "Middlemarch", status="reading", started=date(2026, 12, 16)),
    ]
    return older + week


def _build(books, v2=ENOUGH, history=(), voice="playful", **kw):
    return build_digest(name="Mira", books=books, v2=v2, history=list(history), voice=voice,
                        period=period_of(datetime.combine(TODAY, datetime.min.time())), today=TODAY, **kw)


def _kinds(d):
    return [s["kind"] for s in d["sections"]]


def test_the_week_is_finished_set_down_and_started_inside_its_seven_days():
    books = _shelf() + [
        _book(20, "Backfilled", finished=date(2026, 6, 1)),             # logged now, read in June
        _book(21, "Let go", status="abandoned", set_down=date(2026, 12, 18)),
        _book(22, "Next week", finished=TODAY),                          # the week ends before today
    ]
    week = week_books(books, START, TODAY)
    assert [(w.book.title, w.state) for w in week] == [
        ("Klara and the Sun", "finished"), ("The Hobbit", "finished"),
        ("Let go", "set_down"), ("Middlemarch", "started")]


def test_a_busy_week_opens_the_issue_told_in_order_with_weekdays():
    d = _build(_shelf())
    tw = d["sections"][0]
    assert tw["kind"] == "this_week" and d["lead"] == "this_week"
    assert tw["body"].split("\n") == [
        "You finished Klara and the Sun on Tuesday and gave it a ten.",
        "Then The Hobbit on Thursday: comfort.",
        "Middlemarch has been open since Wednesday.",
    ]
    assert d["subject"] == "Klara and the Sun got a ten"
    assert tw["tease"] == "You finished Klara and the Sun on Tuesday and gave it a ten."
    assert [(b["title"], b["state"], b["day"]) for b in tw["data"]["books"]] == [
        ("Klara and the Sun", "finished", "Tuesday"), ("The Hobbit", "finished", "Thursday"),
        ("Middlemarch", "started", "Wednesday")]


def test_what_changed_is_one_true_thing():
    d = _build(_shelf())
    change = next(s for s in d["sections"] if s["kind"] == "change")
    assert change["body"] == "Klara and the Sun is the first book you've ever given a ten."
    # With an earlier ten on the shelf, it says since when instead.
    earlier = _book(30, "Earlier ten", finished=date(2026, 3, 2), intensity=10)
    d = _build(_shelf() + [earlier])
    change = next(s for s in d["sections"] if s["kind"] == "change")
    assert change["body"] == "Klara and the Sun is your first ten since March."


def test_a_quiet_week_has_no_change_and_says_what_is_still_open():
    books = [b for b in _shelf() if b.title not in ("Klara and the Sun", "The Hobbit")]
    books[-1].started_at = date(2026, 11, 2)         # Middlemarch: opened long before this week
    d = _build(books)
    assert d["sections"][0]["body"] == "A quiet week. Middlemarch is still open where you left it."
    assert "change" not in _kinds(d) and d["facts"]["quiet"] is True


def test_the_past_note_is_chosen_to_match_the_week():
    d = _build(_shelf())
    past = next(s for s in d["sections"] if s["kind"] == "past_self")
    # Another Ishiguro, so The Remains of the Day, not the nearer anniversary.
    assert past["data"]["book"] == "The Remains of the Day" and past["data"]["how"] == "author"
    assert past["body"] == "Two years ago you wrote this about The Remains of the Day, another Kazuo Ishiguro:"
    assert "bannister" not in repr(d)                 # the note is read live, never stored


def test_plain_says_the_same_facts_without_teasing():
    d = _build(_shelf(), voice="plain")
    assert d["voice"] == "plain"
    assert d["sections"][0]["body"].split("\n")[0] == "You finished Klara and the Sun on Tuesday and gave it 10."
    assert d["subject"] == "Klara and the Sun: 10 out of 10"
    assert next(s for s in d["sections"] if s["kind"] == "change")["body"] == "Klara and the Sun is your first 10."


def test_a_finished_book_without_a_feeling_is_the_one_small_action():
    books = _shelf()
    books[6].emotions = {}                            # The Hobbit, no feeling yet
    d = _build(books)
    assert "Then The Hobbit on Thursday, still without a feeling." in d["sections"][0]["body"]
    assert d["action"]["label"] == "Give The Hobbit a feeling"
    assert d["action"]["link"] == f"/?entry={books[6].id}"


def test_at_most_two_back_pages_and_the_question_closes():
    d = _build(_shelf(), question_answers=0)
    back = {"archetype_letter", "while_away", "drift", "weather", "emotion_of_week"}
    assert len([k for k in _kinds(d) if k in back]) <= 2
    assert _kinds(d)[-1] == "weekly_question"


def test_the_archetype_letter_comes_once_a_month():
    first = _build(_shelf())
    assert "archetype_letter" in _kinds(first) and first["letter_month"] == "2026-12"
    again = _build(_shelf(), history=[first])
    assert "archetype_letter" not in _kinds(again)


def test_welcome_back_after_two_quiet_issues():
    quiet = {"facts": {"quiet": True}, "sections": [{"kind": "this_week"}]}
    d = _build(_shelf(), history=[quiet, quiet])
    assert d["sections"][0]["body"].startswith("Welcome back.\nYou finished Klara and the Sun")
    assert d["subject"] == "Klara and the Sun got a ten"        # a ten still beats "back"


def test_long_quiet_runs_send_every_other_week():
    books = [b for b in _shelf() if b.title not in ("Klara and the Sun", "The Hobbit", "Middlemarch")]
    sent, history = [], []
    for _ in range(10):
        d = _build(books, history=history)
        sent.append(not d.get("skipped"))
        history.insert(0, d)
    assert sent == [True] * 6 + [False, True, False, True]


def test_older_books_given_feelings_this_week_are_mentioned_not_listed():
    books = _shelf()
    for b in books[:3]:
        b.felt_at = date(2026, 12, 18)
    assert "You also went back and gave feelings to three books from before." in _build(books)["sections"][0]["body"]


def test_every_new_line_has_both_voices():
    assert copy.missing_copy([], []) == [] or all(
        not m.startswith(("WEEK", "HEADLINES", "CHANGE", "PAST_INTROS")) for m in copy.missing_copy([], []))
    for group in (copy.WEEK, copy.HEADLINES, copy.CHANGE):
        for voices in group.values():
            assert set(voices) == {"playful", "plain"}


# ── The page reads this week's notes live, for their owner only ───────────────

@pytest.fixture
def no_push(monkeypatch):
    from app.services import notification_service

    async def fake_push(db, user_id, kind, payload):
        return 1
    monkeypatch.setattr(notification_service, "push_to_user", fake_push)


async def test_the_page_shows_this_weeks_notes_live(client, no_push):
    from app.services.digest_service import run_due_digests

    await client.post("/api/auth/register", json={
        "email": "wk@example.com", "username": "dg_wk", "password": "hunter2pass"})
    r = await client.post("/api/auth/login", json={"email": "wk@example.com", "password": "hunter2pass"})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    now = datetime(2026, 12, 20, 9, 5, tzinfo=timezone.utc)
    e = (await client.post("/api/entries", headers=h, json={
        "title": "Klara and the Sun", "status": "finished", "finished_at": "2026-12-15",
        "emotions": [{"emotion_id": "grief", "strength": 9}], "notes": "the sun, the sun"})).json()
    await run_due_digests(now)
    period = period_of(due_at(None, now))
    page = (await client.get(f"/api/digest/{period}", headers=h)).json()
    tw = page["sections"][0]
    assert tw["kind"] == "this_week"
    assert tw["reveal"]["notes"] == {e["id"]: "the sun, the sun"}
    # Edited afterwards: the page says what's there now.
    r = await client.put(f"/api/entries/{e['id']}", headers=h, json={"notes": "changed my mind"})
    assert r.status_code == 200, r.text
    page = (await client.get(f"/api/digest/{period}", headers=h)).json()
    assert page["sections"][0]["reveal"]["notes"] == {e["id"]: "changed my mind"}

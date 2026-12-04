"""Section C decisions from the fix brief, as built.

#5   books that didn't land vote less ("mixed" half, "not for me" not at all),
     and the echo claims a pull only past the switch margin
#27  "it was fine" records no feeling
#28  where "something else…" was typed is kept, and only beside the text
#29  a season needs real reading time behind it
"""

import uuid
from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import dna_signals as sig

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
COMFORT = ["comfort", "attachment"]       # one side of the shelf
THRILL = ["thrill", "shock"]              # the other


def _book(i, feelings, intensity=8, verdict="liked", day=None, dated=True):
    day = day if day is not None else T0 + timedelta(days=7 * i)
    return sig.entry_sig({
        "id": str(uuid.uuid4()), "title": f"B{i}", "emotions": feelings, "intensity": intensity,
        "status": "finished", "verdict": verdict,
        "finished_at": day.date() if dated else None,
        "created_at": day if dated else T0 + timedelta(days=400, minutes=i),
    })


def _shelf(n=14):
    return [_book(i, COMFORT) for i in range(n)]


# ── #5 ──────────────────────────────────────────────────────────────────────

def test_a_not_for_me_book_casts_no_vote():
    shelf = _shelf()
    without = sig.replay_climate(shelf)["scores"]
    with_it = sig.replay_climate(shelf + [_book(20, THRILL, 10, "not_for_me")])["scores"]
    assert with_it == pytest.approx(without)


def test_a_mixed_book_votes_at_half_weight():
    shelf = _shelf()
    base = sig.replay_climate(shelf)["scores"]["adrenaline_seeker"]
    liked = sig.replay_climate(shelf + [_book(20, THRILL, 6, "liked")])["scores"]["adrenaline_seeker"]
    mixed = sig.replay_climate(shelf + [_book(20, THRILL, 6, "mixed")])["scores"]["adrenaline_seeker"]
    assert base < mixed < liked


def test_a_low_mixed_book_reads_like_its_type_instead_of_pulling():
    """The Family Upstairs: 4/10, mixed, "pulled you toward Adrenaline Seeker"."""
    shelf = [_book(i, COMFORT, 9) for i in range(30)]
    low = _book(40, THRILL, 4, "mixed")
    echo = sig.echo_for(low.entry_id, shelf + [low])
    assert echo["book_type"] == "adrenaline_seeker"
    assert echo["relation"] == "reads_like"
    loved = _book(40, THRILL, 10, "loved")
    assert sig.echo_for(loved.entry_id, shelf[:12] + [loved])["relation"] == "pulled"


# ── #29 ─────────────────────────────────────────────────────────────────────

def test_books_logged_in_one_evening_are_not_a_season():
    evening = T0 + timedelta(days=300)
    shelf = [_book(i, THRILL, day=evening + timedelta(minutes=i)) for i in range(14)]
    assert sig.replay_season(shelf)["season_id"] is None


def test_undated_books_never_start_a_season():
    shelf = [_book(i, THRILL, dated=False) for i in range(14)]
    assert sig.replay_season(shelf)["season_id"] is None


def test_books_read_over_weeks_make_a_season():
    assert sig.replay_season([_book(i, THRILL) for i in range(14)])["season_id"] == "adrenaline_seeker"


def test_a_burst_of_new_books_cannot_turn_a_season_on_its_own():
    shelf = [_book(i, COMFORT) for i in range(14)]
    home = sig.replay_season(shelf)["season_id"]
    burst = T0 + timedelta(days=200)
    shelf += [_book(20 + i, THRILL, day=burst + timedelta(minutes=i)) for i in range(6)]
    assert sig.replay_season(shelf)["season_id"] == home


# ── #27 / #28: the entry API ────────────────────────────────────────────────

async def _auth(client):
    await client.post("/api/auth/register", json={
        "email": "c@example.com", "username": "cdecide", "password": "hunter2pass"})
    r = await client.post("/api/auth/login", json={"email": "c@example.com", "password": "hunter2pass"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


@pytest.mark.asyncio
async def test_it_was_fine_records_no_feeling_and_no_intensity(client):
    h = await _auth(client)
    r = await client.post("/api/entries", headers=h, json={
        "title": "Fine", "status": "finished", "finished_at": str(date(2026, 11, 1)),
        "felt_fine": True, "emotions": []})
    e = r.json()
    assert (e["felt_fine"], e["intensity"], e["emotions"]) == (True, None, [])

    # Tagging a feeling later replaces the answer; it never sits beside one.
    r = await client.put(f"/api/entries/{e['id']}", headers=h,
                         json={"emotions": [{"emotion_id": "comfort", "strength": 5}]})
    assert (r.json()["felt_fine"], r.json()["intensity"]) == (False, 5)


@pytest.mark.asyncio
async def test_it_was_fine_is_dropped_when_sent_with_feelings(client):
    h = await _auth(client)
    r = await client.post("/api/entries", headers=h, json={
        "title": "Both", "felt_fine": True, "emotions": [{"emotion_id": "joy", "strength": 7}]})
    assert r.json()["felt_fine"] is False


@pytest.mark.asyncio
async def test_the_family_is_kept_only_beside_free_text(client):
    h = await _auth(client)
    r = await client.post("/api/entries", headers=h, json={
        "title": "Words", "other_feeling": "unsettled but fond", "other_feeling_family": "it held me"})
    e = r.json()
    assert (e["other_feeling"], e["other_feeling_family"]) == ("unsettled but fond", "it held me")

    r = await client.put(f"/api/entries/{e['id']}", headers=h, json={"other_feeling": ""})
    assert (r.json()["other_feeling"], r.json()["other_feeling_family"]) == (None, None)

    r = await client.post("/api/entries", headers=h, json={
        "title": "No words", "other_feeling_family": "it held me"})
    assert r.json()["other_feeling_family"] is None

    r = await client.post("/api/entries", headers=h, json={
        "title": "Bad", "other_feeling": "x", "other_feeling_family": "it bored me"})
    assert r.status_code == 422

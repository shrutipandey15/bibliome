"""Seasons that don't flip on every save (fix brief #4).

Reading order was (read date, entry id). Books logged on one day without a
finish date of their own — every book under the old "finished = today" default
— all shared a read date, so they were ordered by their random UUIDs. Each new
save landed at a random spot in that day and reshuffled which books formed the
6-book season window, so the season replay changed its answer about books that
had not changed. Same-day books now keep the order they were logged in.
"""

import random
import uuid
from datetime import datetime, timedelta, timezone

from app.services import dna_signals as sig

DAY = datetime(2026, 12, 2, tzinfo=timezone.utc)
FEELINGS = [["thrill", "shock"], ["grief", "haunted"], ["desire", "swoon"], ["comfort"],
            ["dread"], ["longing", "grief"], ["catharsis"], ["attachment", "joy"], ["awe"]]


def _book(i, feelings, intensity=8, paired=False):
    # paired: two books per read day, 12 days apart — six books span 24 days, past
    # the 21-day season minimum (#29), with a same-day tie in every pair.
    day = DAY + timedelta(days=12 * (i // 2)) if paired else DAY
    return sig.entry_sig({
        "id": str(uuid.uuid4()), "title": f"B{i}", "emotions": feelings, "intensity": intensity,
        "status": "finished", "finished_at": day.date(),
        "created_at": DAY + timedelta(minutes=i),
    })


def test_same_day_books_keep_their_logging_order():
    books = [_book(i, FEELINGS[i % len(FEELINGS)]) for i in range(12)]
    order = [s.title for s in sig._reading_order(books)]
    assert order == [f"B{i}" for i in range(12)]


def test_a_new_save_never_rewrites_the_season_history_before_it():
    rng = random.Random(7)
    shelf = []
    previous = None
    for i in range(40):
        shelf.append(_book(i, rng.choice(FEELINGS), rng.randint(4, 10), paired=True))
        seasons = sig.replay_season(shelf)["seasons"]
        if previous is not None:
            # Everything already decided stays decided: only the open season may
            # grow or close, and new ones may follow it.
            closed_before = [s for s in previous if s["to"] is not None]
            assert seasons[:len(closed_before)] == closed_before
        previous = seasons
    assert len(previous) >= 2       # seasons really turned, so the check above bit


def test_an_echo_never_credits_a_turn_to_a_book_that_points_elsewhere():
    """'Deep in X territory' and 'your season just turned: Y' in one toast."""
    rng = random.Random(3)
    shelf = []
    prev = None
    for i in range(60):
        shelf.append(_book(i, rng.choice(FEELINGS), rng.randint(4, 10), paired=True))
        state = sig.dna_state(shelf)
        echo = sig.echo_for(shelf[-1].entry_id, shelf, after=state, prev=prev)
        if echo and echo["extra"] and echo["extra"]["kind"] == "season":
            assert echo["book_type"] == echo["extra"]["id"], (i, echo)
        if echo and echo["extra"] and echo["extra"]["kind"] == "shift":
            assert echo["book_type"] == echo["extra"]["to"], (i, echo)
        prev = sig.compact_state(state)


def test_a_moment_on_an_undated_book_carries_no_date():
    """#8: an undated book's moment must not be dated by the day it was logged."""
    shelf = []
    for i in range(16):   # FIRST_BLIND_SPOT_BOOKS tagged books without awe…
        shelf.append(sig.entry_sig({"id": f"d{i}", "title": f"D{i}", "emotions": ["grief"],
                                    "intensity": 7, "status": "finished",
                                    "finished_at": (DAY - timedelta(days=100 - i)).date(),
                                    "created_at": DAY}))
    # …then awe for the first time, on a book logged without a finish date.
    shelf.append(sig.entry_sig({"id": "u", "title": "Undated", "emotions": ["awe"], "intensity": 8,
                                "status": "finished", "finished_at": None,
                                "created_at": DAY + timedelta(hours=1)}))
    firsts = [m for m in sig.firsts(shelf) if m["entry_id"] == "u"]
    assert firsts and firsts[0]["date"] is None
    dated = sig.firsts(shelf[:-1] + [sig.entry_sig({"id": "v", "title": "Dated", "emotions": ["awe"],
                                                     "intensity": 8, "status": "finished",
                                                     "finished_at": DAY.date(), "created_at": DAY})])
    assert [m["date"] for m in dated if m["entry_id"] == "v"] == [DAY.date().isoformat()]

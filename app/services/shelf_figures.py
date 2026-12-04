"""What "books read" and "average intensity" mean — once, for every surface.

Lives on its own so the DNA engine, the signal math, the stats endpoints and the
profile can all import it without an import cycle (dna_signals imports
dna_engine). The browser mirrors this rule in src/services/shelfFigures.js; the
two are pinned to the same seeded shelf by tests/test_shelf_figures_agree.py and
shelfFigures.test.js.
"""

# Statuses that mean the book was actually opened. A `want_to_read` is a shelved
# intention, not a reading.
OPENED_STATUSES = frozenset({"reading", "finished", "abandoned", "paused", "reread"})


def reading_figures(rows) -> dict:
    """The shelf's two headline figures, defined ONCE (fix brief #2).

    ``rows`` is any iterable of ``(status, intensity)`` pairs — ORM entries,
    loader dicts and sigs all reduce to that.

      books_read     every book the reader opened: any status but want_to_read.
                     A To Read pile is a list of intentions, not reading.
      avg_intensity  the mean over books read that carry an intensity, which is
                     exactly the books with a feeling tagged (an untagged book
                     has none — entry_service.entry_intensity). None, not 0,
                     when nothing is rated: 0 would read as "nothing landed".

    Every surface that prints either number — the shelf, the stats row, the nav
    badge, DNA "The read", the DNA card, Patterns and /me — reads it from here
    (or, in the browser, from the mirror of this rule in shelfFigures.js).
    """
    opened = [i for status, i in rows if (status or "finished") in OPENED_STATUSES]
    rated = [i for i in opened if i is not None]
    return {"books_read": len(opened), "avg_intensity": mean_to_tenth(rated)}


def mean_to_tenth(values: list[int]) -> float | None:
    """Mean of whole numbers to one decimal, halves rounded up, in exact integer
    arithmetic. Not round(): Python rounds halves to even and the browser's
    toFixed rounds them up, so a mean of exactly 8.25 printed 8.2 on one page
    and 8.3 on the other. shelfFigures.js does this same sum."""
    if not values:
        return None
    n = len(values)
    return ((20 * sum(values) + n) // (2 * n)) / 10


if __name__ == "__main__":
    assert mean_to_tenth([8, 8, 8, 9]) == 8.3            # 8.25 rounds up, as in JS
    assert mean_to_tenth([10, 10, 10, 10, 10, 10, 10, 10, 9]) == 9.9
    assert mean_to_tenth([]) is None
    assert reading_figures([("want_to_read", None), ("finished", None), ("finished", 7)]) == \
        {"books_read": 2, "avg_intensity": 7.0}
    print("ok")

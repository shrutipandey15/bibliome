"""The book page (read mode): everything one shelf entry recorded, in one call.

GET /api/entries/{id}/view. Owner only. Reads what was stored — strengths as the
reader set them, dates as given — and computes nothing numeric of its own beyond
the reread comparison, whose rules live here so they can be tested.
"""
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.book_entry import EntryRead
from app.models.dna_moment import DNAMoment
from app.models.echo import Echo, EchoReply
from app.services.entry_service import get_entry_by_id
from app.utils.emotions import EMOTIONS, EMOTIONS_BY_SLUG, RETIRED_BY_SLUG, canonicalize

# How a feeling is named in "How it hit differently". Part of Bibliome's voice
# (spec 6; wording decided 2026-12-06): each feeling's plain name, except where a
# name reads wrongly in "The ___ grew." / "The ___ is gone."
TAKEAWAY_NOUN = {
    "grief": "heartbreak", "catharsis": "release", "haunted": "haunting",
    "thrill": "pull", "dread": "dread", "shock": "shock", "rage": "anger",
    "comfort": "comfort", "attachment": "attachment", "nostalgia": "nostalgia",
    "joy": "joy", "amusement": "laughter", "hope": "hope",
    "swoon": "swoon", "desire": "chemistry", "longing": "longing",
    "conflicted": "guilty pleasure",
    "awe": "wonder", "recognition": "recognition", "insight": "insight", "beauty": "beauty",
}
assert set(TAKEAWAY_NOUN) == set(EMOTIONS_BY_SLUG), "every feeling needs a takeaway noun"

# A change this big (or a feeling arriving at least this strong) is what the
# takeaway talks about. Smaller moves are listed but not narrated.
BIG_CHANGE = 3
DIFF_ROWS = 5
_CATALOG_ORDER = {e["slug"]: i for i, e in enumerate(EMOTIONS)}
_OPEN = ("want_to_read", "reading", "paused")


def _feeling(slug: str, strength: int) -> dict:
    canon = canonicalize(slug) or slug
    e = EMOTIONS_BY_SLUG.get(canon) or RETIRED_BY_SLUG.get(canon)
    return {
        "slug": canon,
        "phrase": e["phrase"] if e else canon,
        "name": e["name"] if e else canon,
        "family_phrase": e["family"] if e and canon in EMOTIONS_BY_SLUG else None,
        "color": e["color"] if e else None,
        "intensity": strength,
    }


def _order(slug: str) -> int:
    return _CATALOG_ORDER.get(slug, len(_CATALOG_ORDER))


def feelings_of(read: EntryRead) -> list[dict]:
    """Strongest first; equal strengths in the picker's order."""
    if read.status == "want_to_read":
        return []                    # a To Read never shows an intensity (#36)
    rows = [_feeling(e.emotion_id, e.strength) for e in read.emotions]
    return sorted(rows, key=lambda f: (-f["intensity"], _order(f["slug"])))


def diff_reads(before: dict[str, int], after: dict[str, int]) -> list[dict]:
    """Rows of what changed between two reads' feelings ({slug: strength}),
    biggest change first (ties in the picker's order), at most DIFF_ROWS."""
    rows = []
    for slug in before.keys() | after.keys():
        b, a = before.get(slug), after.get(slug)
        if b == a:
            continue
        kind = "new" if b is None else "gone" if a is None else "changed"
        size = abs((a or 0) - (b or 0))
        rows.append({**{k: v for k, v in _feeling(slug, a or b).items() if k != "intensity"},
                     "from": b, "to": a, "kind": kind, "_size": size})
    rows.sort(key=lambda r: (-r["_size"], _order(r["slug"])))
    for r in rows:
        del r["_size"]
    return rows[:DIFF_ROWS]


def takeaway(before: dict[str, int], after: dict[str, int]) -> str:
    """One line from fixed templates (spec 6), never generated.

    Drops: a feeling gone, or down BIG_CHANGE or more. Rises: up BIG_CHANGE or
    more, or a new feeling at BIG_CHANGE or more. The biggest of each is named; a
    feeling that's gone "is gone", one that shrank "faded"; one that grew "grew",
    one that's new "arrived".
    """
    drops, rises = [], []
    for slug in before.keys() | after.keys():
        b, a = before.get(slug), after.get(slug)
        if b is not None and (a is None or b - a >= BIG_CHANGE):
            drops.append((b - (a or 0), -_order(slug), slug, a is None))
        elif a is not None and (b is None and a >= BIG_CHANGE or b is not None and a - b >= BIG_CHANGE):
            rises.append((a - (b or 0), -_order(slug), slug, b is None))
    drop, rise = max(drops, default=None), max(rises, default=None)

    def noun(slug):
        return TAKEAWAY_NOUN.get(slug, slug)

    if drop:
        drop_line = f"The {noun(drop[2])} {'is gone' if drop[3] else 'faded'}."
    if rise:
        verb = "arrived" if rise[3] else "grew"
        if drop:
            lead = noun(rise[2]).capitalize() if rise[3] else f"The {noun(rise[2])}"
            return f"{drop_line} {lead} {verb}."
        return f"{noun(rise[2]).capitalize()} {verb} this time."
    if drop:
        return drop_line
    return "It hit you the same way twice."


def _strengths(read: EntryRead) -> dict[str, int]:
    return {(canonicalize(e.emotion_id) or e.emotion_id): e.strength for e in read.emotions}


def _comparable(read: EntryRead) -> bool:
    # A read still open, or with nothing logged, didn't "hit" any way yet:
    # comparing it would announce every feeling as gone.
    return read.status not in _OPEN and bool(read.emotions)


def _read_payload(read: EntryRead, earlier: list[EntryRead]) -> dict:
    line, line_from = (read.quote or "").strip() or None, None
    if line is None:
        # On a reread with no line this time, the most recent earlier one, labelled.
        for r in reversed(earlier):
            if (r.quote or "").strip():
                line, line_from = r.quote.strip(), r.read_number
                break
    return {
        "read_number": read.read_number,
        "status": read.status,
        "started_at": read.started_at,
        "finished_at": read.finished_at,
        "set_down_at": read.set_down_at,
        "stopped_at": read.stopped_at,
        "land": read.verdict,
        "dnf_reason": read.dnf_reason,
        "felt_fine": read.felt_fine,
        "other_feeling": read.other_feeling,
        # Carried for the edit form, which is seeded from this read.
        "progress": read.progress,
        "verdict_reason": read.verdict_reason,
        "other_feeling_family": read.other_feeling_family,
        "arc": ({"start": read.arc_start_emotion_id, "middle": read.arc_middle_emotion_id,
                 "end": read.arc_end_emotion_id, "thought": read.finish_thought}
                if read.arc_start_emotion_id else None),
        "own_line": (read.quote or "").strip() or None,
        "feelings": feelings_of(read),
        "line": line,
        "line_from_read": line_from,
        "notes": read.notes,
    }


async def book_view(db: AsyncSession, entry_id: uuid.UUID, user_id: uuid.UUID,
                    read_number: int | None = None) -> dict | None:
    """None when the entry isn't this user's (the router answers 404 either way)
    or has no read with that number."""
    entry = await get_entry_by_id(db, entry_id, user_id)
    if entry is None:
        return None
    reads = entry.reads                                  # oldest first
    selected = reads[-1] if read_number is None else next(
        (r for r in reads if r.read_number == read_number), None)
    if selected is None:
        return None
    earlier = [r for r in reads if r.read_number < selected.read_number]

    diff = None
    if earlier and _comparable(selected) and _comparable(earlier[-1]):
        before, after = _strengths(earlier[-1]), _strengths(selected)
        diff = {"from_read": earlier[-1].read_number, "to_read": selected.read_number,
                "rows": diff_reads(before, after), "takeaway": takeaway(before, after)}

    reply_count = (select(func.count(EchoReply.id))
                   .where(EchoReply.echo_id == Echo.id, EchoReply.status == "active")
                   .scalar_subquery())
    echoes = (await db.execute(
        select(Echo, reply_count)
        .where(Echo.entry_id == entry.id, Echo.author_id == user_id, Echo.status != "removed")
        .order_by(Echo.created_at.desc())
    )).all()

    read_of = {r.id: r for r in reads}
    moments = (await db.execute(
        select(DNAMoment).where(DNAMoment.entry_id == entry.id, DNAMoment.kind == "first")
        .order_by(DNAMoment.created_at)
    )).scalars().all()
    firsts = []
    for m in moments:
        read = read_of.get(m.read_id) if m.read_id else reads[0]
        # Every read view shows the book's firsts; each keeps the read it happened on
        # (the client labels one from another read). Filtering to the selected read
        # hid them on a reread, whose newest read opens by default (UI brief, 1984).
        if read is None or not m.emotion:
            continue
        f = _feeling(m.emotion, 0)
        firsts.append({"slug": f["slug"], "phrase": f["phrase"], "read_number": read.read_number,
                       "occurred_at": read.finished_at})

    return {
        "entry": {"id": entry.id, "title": entry.title, "author": entry.author,
                  "cover_url": entry.cover_url, "isbn": entry.isbn, "status": entry.status},
        # Newest first (spec 3.3). A To Read pile is not a read.
        "reads": [_read_payload(r, [x for x in reads if x.read_number < r.read_number])
                  for r in reversed(reads)],
        "read_count": sum(1 for r in reads if r.status != "want_to_read"),
        "selected_read": selected.read_number,
        "diff": diff,
        "echoes": [{"id": e.id, "text": e.body,
                    "tags": [{k: v for k, v in _feeling(t, 0).items() if k != "intensity"}
                             for t in (e.primary_emotion, e.secondary_emotion) if t],
                    "created_at": e.created_at, "reply_count": n, "read_number": e.read_number}
                   for e, n in echoes],
        "firsts": firsts,
    }

import uuid
from datetime import date, datetime

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.book_entry import READ_FIELDS, BookEntry, EntryEmotion, EntryRead, EntryReadEmotion
from app.schemas.entry import EntryCreate, EntryUpdate
from app.services.book_identity import resolve_book
from app.services.book_search import normalize
from app.utils.emotions import canonicalize


class InvalidCursor(ValueError):
    """Raised when a pagination cursor cannot be parsed. Router maps this to 400."""


def _encode_cursor(entry: BookEntry) -> str:
    """Opaque keyset cursor: created_at + id, so ties on created_at are stable."""
    return f"{entry.created_at.isoformat()}|{entry.id}"


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        ts_raw, id_raw = cursor.rsplit("|", 1)
        return datetime.fromisoformat(ts_raw), uuid.UUID(id_raw)
    except (ValueError, AttributeError):
        raise InvalidCursor(f"Malformed pagination cursor: {cursor!r}")


def entry_intensity(strengths: list[int], given: int | None) -> int | None:
    """The one rule for a book's intensity (fix brief #1).

    There is no intensity input: a book's intensity is how hard its strongest
    feeling landed. So a book with no feeling tagged has NO intensity — not a 5.
    The old default stored a 5 on every untagged book (TBR adds, imports, a book
    shelved before tagging) and averaged it in with the real ones. With feelings,
    an explicit value wins (the finish flow's "final intensity"); otherwise it is
    the strongest feeling's strength.
    """
    if not strengths:
        return None
    return given if given is not None else max(strengths)


# A book that was open when it was marked finished is being finished NOW, so
# today is the reader's own answer. Any other path to "finished" (logging a book
# read months ago, an edit, an import) has no date unless the reader gives one:
# stamping today put the logging date on books read long ago, and DNA moments
# then dated them by it (fix brief #8).
OPEN_STATUSES = ("reading", "paused")


def finished_today_if_open(previous_status: str | None, finished_at: date | None) -> date | None:
    if finished_at is None and previous_status in OPEN_STATUSES:
        return date.today()
    return finished_at


async def shelve_book(
    db: AsyncSession,
    user_id: uuid.UUID,
    title: str,
    author: str | None = None,
    cover_url: str | None = None,
    isbn: str | None = None,
) -> tuple[BookEntry, bool]:
    """Put a book on the shelf as `want_to_read`, idempotently (B2.2).

    The shared path for every surface that shelves a book in one tap — TBR
    fast-add from search and echo's "to my shelf" — because they are the same act
    and must dedupe by the same rule. Returns ``(entry, created)``; `created` is
    False when the book was already on the shelf.

    Two guarantees the deliberate `create_entry` path doesn't need and doesn't
    make. A one-tap surface has no confirmation step, so the same book gets tapped
    twice; and the book may already be there under a status that represents real
    reading. **An existing entry is returned untouched** — shelving never demotes
    a finished book back to intention.
    """
    t_norm = normalize(title)
    a_norm = normalize(author or "")

    existing = (await db.execute(
        select(BookEntry).where(BookEntry.user_id == user_id)
    )).scalars().all()
    for e in existing:
        if normalize(e.title) == t_norm and normalize(e.author or "") == a_norm:
            return await get_entry_by_id(db, e.id, user_id), False

    # Same find-or-create as every other write path, so a book shelved from search
    # lands on the same canonical row as one logged in full (B8.1).
    book = await resolve_book(db, title, author, isbn, cover_url)
    entry = BookEntry(
        user_id=user_id,
        book_id=book.id if book else None,
        title=title,
        author=author,
        cover_url=cover_url or (book.cover_url if book else None),
        isbn=isbn,
        status="want_to_read",
        emotions=[],
        reads=[EntryRead(read_number=1, status="want_to_read", emotions=[])],
    )
    db.add(entry)
    await db.flush()
    return await get_entry_by_id(db, entry.id, user_id), True


# ── Reads (book page spec 5c) ────────────────────────────────────────────────
#
# Each time through a book is an EntryRead, with its own feelings, land, line,
# notes and dates. The BookEntry row keeps the same columns as a COPY of the read
# that counts, so the DNA engine, the figures and every shelf reader keep reading
# BookEntry and never need to know reads exist. Every write goes:
#   change a read (_apply_to_read / _start_reread)  →  project(entry)
# and nothing else writes those columns.

# Belong to the book, not to a read. Everything else in an update is per read.
ENTRY_FIELDS = ("title", "author", "cover_url", "isbn")
# Shown on the shelf as "where you are now", so they follow the newest read even
# while an earlier finished read is the one that counts.
CURRENT_FIELDS = ("status", "started_at", "progress")


class ReadNotFound(LookupError):
    """The entry has no read with that number (router maps to 404)."""


def counted_read(reads: list[EntryRead]) -> EntryRead:
    """The read that counts toward DNA, seasons and eras: the latest finished
    one; before any read is finished, the latest one. Earlier reads are history.

    The one place this rule lives (spec 5c / decision 9.1). ``reads`` is oldest
    first and never empty.
    """
    finished = [r for r in reads if r.status == "finished"]
    return finished[-1] if finished else reads[-1]


def _sync_emotions(rows: list, wanted: dict[str, int], make) -> None:
    """Make ``rows`` (an ORM collection) carry exactly ``wanted``, in place.

    Updates strengths where the feeling is already there instead of deleting and
    re-adding it: the unit of work inserts before it deletes, so a delete+add of
    the same feeling would trip its unique constraint.
    """
    have = {r.emotion_id: r for r in rows}
    for slug, row in have.items():
        if slug not in wanted:
            rows.remove(row)
    for slug, strength in wanted.items():
        if slug in have:
            have[slug].strength = strength
        else:
            rows.append(make(slug, strength))


def _read_emotion(slug: str, strength: int) -> EntryReadEmotion:
    return EntryReadEmotion(emotion_id=slug, strength=strength)


def project(entry: BookEntry) -> None:
    """Copy the counted read onto the entry (its CURRENT_FIELDS from the newest
    read). ``entry.reads`` must be loaded."""
    reads = entry.reads
    counted, current = counted_read(reads), reads[-1]
    for field in READ_FIELDS:
        setattr(entry, field, getattr(current if field in CURRENT_FIELDS else counted, field))
    _sync_emotions(entry.emotions, {e.emotion_id: e.strength for e in counted.emotions},
                   lambda slug, n: EntryEmotion(emotion_id=slug, strength=n))
    # The DNA's shelf stamp and its after-save echo key on "the entry touched
    # last"; a feelings-only edit changes no column of its own.
    entry.updated_at = func.now()


def _apply_to_read(read: EntryRead, changes: dict, emotions: list | None,
                   intensity_given: int | None) -> None:
    """One read's update rules. ``changes`` holds only per-read fields."""
    previous_status = read.status
    if "other_feeling" in changes:
        changes["other_feeling"] = (changes["other_feeling"] or "").strip() or None
    for field, value in changes.items():
        setattr(read, field, value)
    # A disappointment reason only belongs to a book that disappointed: moving the
    # verdict back to loved/liked clears it rather than leaving a stale "overhyped".
    if read.verdict not in ("mixed", "not_for_me"):
        read.verdict_reason = None

    # Keep finished_at consistent with status (P5-7): a read that was open and
    # just became finished gets today's date if none was supplied (see
    # finished_today_if_open — any other read stays undated until the reader
    # says); moving to a non-finished status drops the finish date.
    if "status" in changes or "finished_at" in changes:
        if read.status == "finished":
            read.finished_at = finished_today_if_open(previous_status, read.finished_at)
        elif "status" in changes and "finished_at" not in changes:
            read.finished_at = None
    if "status" in changes:
        # Set down: dated by the same rule as a finish — today only when the read
        # was open a moment ago. Never back-filled, never guessed.
        if read.status == "abandoned":
            if previous_status != "abandoned":
                read.set_down_at = date.today() if previous_status in OPEN_STATUSES else None
        else:
            read.set_down_at = None
        # A closed read has no "how far in" — the status is the answer. Leaving the
        # old figure behind would put "43%" next to a book you finished last March.
        if read.status not in OPEN_STATUSES:
            read.progress = None

    if emotions is not None:
        _sync_emotions(read.emotions, {e.emotion_id: e.strength for e in emotions}, _read_emotion)
        strengths = [e.strength for e in emotions]
    else:
        strengths = [e.strength for e in read.emotions]
    # Re-derived on every edit, so clearing a read's feelings clears its
    # intensity and a stale value can't outlive the tags it came from.
    read.intensity = entry_intensity(strengths, intensity_given)
    # "It was fine" is the answer instead of a feeling, never beside one (#27);
    # the family only describes the free text it was typed with (#28).
    read.felt_fine = bool(read.felt_fine) and not strengths
    if not read.other_feeling:
        read.other_feeling_family = None


def _start_reread(entry: BookEntry) -> None:
    """'Reread' is an action, not a state: it opens Read N+1 and leaves every
    earlier read exactly as it was. Only a finished read can be read again; on
    any other read it simply means "I'm reading it" (picking a set-down book back
    up resumes the same read — spec 5d)."""
    current = entry.reads[-1]
    if current.status != "finished":
        _apply_to_read(current, {"status": "reading"}, None, current.intensity)
        return
    # Today is the reader's own answer: they are telling us they started it again
    # now, exactly as finishing an open book is dated today.
    entry.reads.append(EntryRead(read_number=current.read_number + 1, status="reading",
                                 started_at=date.today()))


def ensure_first_read(entry: BookEntry) -> None:
    """Give an entry built straight from columns (imports, scripts) its Read 1,
    copied from those columns, exactly as migration 048 did for every entry."""
    if entry.reads:
        return
    read = EntryRead(read_number=1, **{f: getattr(entry, f) for f in READ_FIELDS})
    # Columns left unset on a new object are None here, not their server default.
    read.status = "finished" if read.status in (None, "reread") else read.status
    read.felt_fine = bool(read.felt_fine)
    entry.status = read.status
    read.emotions = [_read_emotion(e.emotion_id, e.strength) for e in entry.emotions]
    entry.reads = [read]


async def create_entry(db: AsyncSession, user_id: uuid.UUID, data: EntryCreate) -> BookEntry:
    """Create a new book entry: the book, and its Read 1."""
    # 'reread' on a new entry is one read logged: a book read again before
    # Bibliome knew about it. Its earlier reads were never recorded here.
    status = data.status or "finished"
    if status == "reread":
        status = "finished"
    book = await resolve_book(db, data.title, data.author, data.isbn, data.cover_url)
    entry = BookEntry(
        user_id=user_id,
        book_id=book.id if book else None,
        title=data.title,
        author=data.author,
        # A title typed without picking a search result has no cover; the
        # catalog's own, when it has one, is the same book's (fix brief #15).
        cover_url=data.cover_url or (book.cover_url if book else None),
        isbn=data.isbn,
        emotions=[],
        reads=[],
    )
    read = EntryRead(read_number=1, status=status, emotions=[])
    changes = data.model_dump(exclude={"emotions", "intensity", *ENTRY_FIELDS})
    changes["status"] = status
    # A new entry was not open a moment ago, so there is no "finished today" to
    # infer (finished_today_if_open): only the date the reader gave.
    _apply_to_read(read, changes, data.emotions, data.intensity)
    entry.reads.append(read)
    project(entry)
    db.add(entry)
    await db.flush()
    return await get_entry_by_id(db, entry.id, user_id)


async def get_entry_by_id(
    db: AsyncSession, entry_id: uuid.UUID, user_id: uuid.UUID
) -> BookEntry | None:
    """Get a single entry (with emotions) belonging to a user."""
    result = await db.execute(
        select(BookEntry)
        .options(selectinload(BookEntry.emotions), selectinload(BookEntry.reads))
        .where(BookEntry.id == entry_id, BookEntry.user_id == user_id)
    )
    return result.scalar_one_or_none()


async def list_entries(
    db: AsyncSession,
    user_id: uuid.UUID,
    limit: int = 20,
    cursor: str | None = None,
    page: int | None = None,
    per_page: int | None = None,
    q: str | None = None,
    emotion: str | None = None,
) -> tuple[list[BookEntry], int, str | None]:
    """
    List a user's entries. Returns (entries, total_count, next_cursor).

    Supports two modes:
    - Cursor-based (preferred): pass cursor from previous response's next_cursor
    - Offset-based (legacy): pass page + per_page

    Optional in-library filters (B2.9): `q` matches title/author (case-insensitive
    substring); `emotion` keeps only entries tagged with that (canonicalized) slug.
    Both filters apply to the total count and the keyset window alike.

    Entries are ordered newest-first with a stable tie-break: (created_at, id) DESC.
    The cursor encodes both fields so entries sharing a timestamp (bulk imports,
    same-second creates) are neither skipped nor duplicated across pages.

    Raises InvalidCursor on a malformed cursor (router maps to 400) rather than
    silently restarting from page 1 — that silent restart made clients loop.
    """
    # Filters shared by the count and the page query.
    filters = [BookEntry.user_id == user_id]
    if q:
        like = f"%{q.strip()}%"
        filters.append(or_(BookEntry.title.ilike(like), BookEntry.author.ilike(like)))
    if emotion:
        canon = canonicalize(emotion) or emotion
        filters.append(BookEntry.emotions.any(EntryEmotion.emotion_id == canon))

    # One COUNT for the total (part of the response contract / shelf display).
    # The former second COUNT (has_next) is gone: we over-fetch by one row instead.
    count_result = await db.execute(select(func.count(BookEntry.id)).where(*filters))
    total = count_result.scalar_one()

    query = (
        select(BookEntry)
        .options(selectinload(BookEntry.emotions))
        .where(*filters)
        .order_by(BookEntry.created_at.desc(), BookEntry.id.desc())
    )

    legacy_offset = cursor is None and page is not None and per_page is not None
    if legacy_offset:
        # Legacy offset mode (kept for backward compat).
        offset = (page - 1) * per_page
        result = await db.execute(query.offset(offset).limit(per_page))
        entries = list(result.scalars().all())
        return entries, total, None

    if cursor:
        cursor_ts, cursor_id = _decode_cursor(cursor)
        # Composite keyset: strictly "older" than the cursor row in (created_at, id).
        query = query.where(
            tuple_(BookEntry.created_at, BookEntry.id) < (cursor_ts, cursor_id)
        )

    # Over-fetch one row to detect a next page without a second COUNT.
    result = await db.execute(query.limit(limit + 1))
    rows = list(result.scalars().all())

    has_next = len(rows) > limit
    entries = rows[:limit]
    next_cursor = _encode_cursor(entries[-1]) if has_next and entries else None

    return entries, total, next_cursor


def _read_numbered(entry: BookEntry, read_number: int | None) -> EntryRead:
    if read_number is None:
        return entry.reads[-1]
    for r in entry.reads:
        if r.read_number == read_number:
            return r
    raise ReadNotFound(read_number)


async def _reload(db: AsyncSession, entry: BookEntry, user_id: uuid.UUID) -> BookEntry:
    # Flush BEFORE expiring. `expire()` on a dirty instance throws away pending
    # in-memory changes rather than writing them.
    entry_id = entry.id
    await db.flush()
    db.expire(entry)
    return await get_entry_by_id(db, entry_id, user_id)


async def update_entry(
    db: AsyncSession, entry_id: uuid.UUID, user_id: uuid.UUID, data: EntryUpdate,
) -> BookEntry | None:
    """Update an entry: the book's own fields, and one read — the newest unless
    ``data.read_number`` names another. Returns None if the entry isn't the user's;
    raises ReadNotFound for a read it doesn't have.

    A status of 'reread' starts the next read (_start_reread) and nothing else
    in the request touches a read: the form was showing the read just finished,
    and copying it into the new one would put Read 1's feelings on Read 2.
    """
    entry = await get_entry_by_id(db, entry_id, user_id)
    if not entry:
        return None
    read = _read_numbered(entry, data.read_number)

    changes = data.model_dump(exclude_unset=True, exclude={"emotions", "intensity", "read_number"})
    book_changes = {k: changes.pop(k) for k in ENTRY_FIELDS if k in changes}
    for field, value in book_changes.items():
        setattr(entry, field, value)
    # Retitling an entry retargets its book identity, so its emotions move to the
    # right aggregate (B8.1). The caller is responsible for recomputing both the
    # old and the new book — see routers/entries.py.
    if {"title", "author", "isbn"} & book_changes.keys() or entry.book_id is None:
        book = await resolve_book(db, entry.title, entry.author, entry.isbn, entry.cover_url)
        entry.book_id = book.id if book else None

    if changes.get("status") == "reread":
        _start_reread(entry)
    else:
        given = data.intensity if "intensity" in data.model_fields_set else read.intensity
        _apply_to_read(read, changes, data.emotions, given)
    project(entry)
    return await _reload(db, entry, user_id)


async def set_status(db: AsyncSession, entry_id: uuid.UUID, user_id: uuid.UUID,
                     status: str) -> BookEntry | None:
    """The status buttons (PATCH /entries/{id}/status): the newest read's status,
    by the same rules as an edit."""
    return await update_entry(db, entry_id, user_id, EntryUpdate(status=status))


async def finish_entry(
    db: AsyncSession,
    entry_id: uuid.UUID,
    user_id: uuid.UUID,
    start_slug: str,
    middle_slug: str,
    end_slug: str,
    thought: str | None,
    intensity: int,
) -> BookEntry | None:
    """Finish the newest read: arc, thought, intensity; add any arc emotions not
    already tagged. Ownership is enforced by get_entry_by_id.
    """
    entry = await get_entry_by_id(db, entry_id, user_id)
    if not entry:
        return None
    read = entry.reads[-1]

    # Canonicalize arc slugs so legacy inputs still land on the right emotion.
    start_slug = canonicalize(start_slug) or start_slug
    middle_slug = canonicalize(middle_slug) or middle_slug
    end_slug = canonicalize(end_slug) or end_slug

    previous_status = read.status
    read.status = "finished"
    read.set_down_at = None
    read.progress = None
    read.arc_start_emotion_id = start_slug
    read.arc_middle_emotion_id = middle_slug
    read.arc_end_emotion_id = end_slug
    read.finish_thought = thought
    # The finish flow always tags its three beats, so the read has feelings and
    # the reader's final intensity stands.
    read.intensity = intensity
    read.felt_fine = False
    read.finished_at = finished_today_if_open(previous_status, read.finished_at)

    # Add arc emotions that weren't already tagged, but DO NOT overwrite the
    # per-emotion strengths the user set at creation (P2-4). New arc emotions
    # default to the overall finish intensity.
    tagged = {e.emotion_id for e in read.emotions}
    for slug in dict.fromkeys((start_slug, middle_slug, end_slug)):
        if slug not in tagged:
            read.emotions.append(_read_emotion(slug, intensity))
    project(entry)
    return await _reload(db, entry, user_id)


async def delete_entry(db: AsyncSession, entry_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    """Delete an entry. Returns True if deleted, False if not found."""
    entry = await get_entry_by_id(db, entry_id, user_id)
    if not entry:
        return False
    await db.delete(entry)
    await db.flush()
    return True
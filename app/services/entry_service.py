import uuid
from datetime import date, datetime

from sqlalchemy import func, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.book_entry import BookEntry, EntryEmotion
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
    )
    db.add(entry)
    await db.flush()
    return await get_entry_by_id(db, entry.id, user_id), True


async def create_entry(db: AsyncSession, user_id: uuid.UUID, data: EntryCreate) -> BookEntry:
    """Create a new book entry with emotions."""
    status = data.status or "finished"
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
        intensity=entry_intensity([e.strength for e in data.emotions], data.intensity),
        quote=data.quote,
        notes=data.notes,
        status=status,
        verdict=data.verdict,
        # A disappointment reason only belongs to a book that disappointed.
        verdict_reason=data.verdict_reason if data.verdict in ("mixed", "not_for_me") else None,
        dnf_reason=data.dnf_reason,
        other_feeling=(other := (data.other_feeling or "").strip() or None),
        other_feeling_family=data.other_feeling_family if other else None,
        felt_fine=bool(data.felt_fine) and not data.emotions,
        # Only an open book carries a progress figure — on a finished one the
        # status already says where you are, and a stale 61% would contradict it.
        progress=data.progress if status in ("reading", "paused") else None,
        started_at=data.started_at,
        # Only what the reader gave: a new entry was not open a moment ago, so
        # there is no "finished today" to infer (finished_today_if_open).
        finished_at=data.finished_at,
    )
    db.add(entry)
    await db.flush()  # Get the entry.id

    # Add emotions
    for emo in data.emotions:
        entry_emotion = EntryEmotion(
            entry_id=entry.id,
            emotion_id=emo.emotion_id,
            strength=emo.strength,
        )
        db.add(entry_emotion)

    await db.flush()

    # Reload with emotions
    return await get_entry_by_id(db, entry.id, user_id)


async def get_entry_by_id(
    db: AsyncSession, entry_id: uuid.UUID, user_id: uuid.UUID
) -> BookEntry | None:
    """Get a single entry (with emotions) belonging to a user."""
    result = await db.execute(
        select(BookEntry)
        .options(selectinload(BookEntry.emotions))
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


async def update_entry(
    db: AsyncSession, entry_id: uuid.UUID, user_id: uuid.UUID, data: EntryUpdate
) -> BookEntry | None:
    """Update an existing entry. Returns None if not found."""
    entry = await get_entry_by_id(db, entry_id, user_id)
    if not entry:
        return None

    previous_status = entry.status
    # Update scalar fields. Intensity is derived (entry_intensity), set below.
    update_data = data.model_dump(exclude_unset=True, exclude={"emotions", "intensity"})
    if "other_feeling" in update_data:
        update_data["other_feeling"] = (update_data["other_feeling"] or "").strip() or None
    for field, value in update_data.items():
        setattr(entry, field, value)
    # A disappointment reason only belongs to a book that disappointed: moving the
    # verdict back to loved/liked clears it rather than leaving a stale "overhyped".
    if entry.verdict not in ("mixed", "not_for_me"):
        entry.verdict_reason = None

    # Retitling an entry retargets its book identity, so its emotions move to the
    # right aggregate (B8.1). The caller is responsible for recomputing both the
    # old and the new book — see routers/entries.py.
    if {"title", "author", "isbn"} & update_data.keys() or entry.book_id is None:
        book = await resolve_book(db, entry.title, entry.author, entry.isbn, entry.cover_url)
        entry.book_id = book.id if book else None

    # Keep finished_at consistent with status (P5-7): a book that was open and
    # just became finished gets today's date if none was supplied (see
    # finished_today_if_open — any other book stays undated until the reader
    # says); clearing to a non-finished status drops the finish date.
    #
    # `reread` keeps its date, for the same reason it does in
    # `checkin_service.update_status` — a reread is evidence the book WAS
    # finished. Both write paths have to agree, or the history survives a status
    # tap and dies on an edit.
    if "status" in update_data or "finished_at" in update_data:
        if entry.status == "finished":
            entry.finished_at = finished_today_if_open(previous_status, entry.finished_at)
        elif (entry.status not in ("finished", "reread")
              and "status" in update_data and "finished_at" not in update_data):
            entry.finished_at = None

    # A closed book has no "how far in" — the status is the answer. Leaving the
    # old figure behind would put "43%" next to a book you finished last March.
    if "status" in update_data and entry.status not in ("reading", "paused"):
        entry.progress = None

    # Update emotions if provided
    if data.emotions is not None:
        # A feelings-only edit changes no column on the entry itself, so its
        # `updated_at` would not move — and the DNA's shelf stamp and its
        # after-save echo both key on "the entry touched last".
        entry.updated_at = func.now()
        # Remove existing emotions
        for existing in entry.emotions:
            await db.delete(existing)
        await db.flush()

        # Add new emotions
        new_emotions = []
        for emo in data.emotions:
            entry_emotion = EntryEmotion(
                entry_id=entry.id,
                emotion_id=emo.emotion_id,
                strength=emo.strength,
            )
            db.add(entry_emotion)
            new_emotions.append(entry_emotion)

        await db.flush()
        strengths = [e.strength for e in data.emotions]
    else:
        strengths = [e.strength for e in entry.emotions]
    # Re-derived on every edit, so clearing a book's feelings clears its
    # intensity and a stale value can't outlive the tags it came from.
    entry.intensity = entry_intensity(
        strengths, data.intensity if "intensity" in data.model_fields_set else entry.intensity)
    # "It was fine" is the answer instead of a feeling, never beside one (#27);
    # the family only describes the free text it was typed with (#28).
    entry.felt_fine = bool(entry.felt_fine) and not strengths
    if not entry.other_feeling:
        entry.other_feeling_family = None

    # Flush BEFORE expiring. `expire()` on a dirty instance throws away pending
    # in-memory changes rather than writing them, so an update that touched only
    # scalars — and therefore never tripped the autoflush inside `resolve_book`
    # or the emotions rewrite — was silently discarded. A PUT of {"progress": 41}
    # or {"notes": "..."} alone returned 200 and saved nothing.
    await db.flush()

    # Expire the entry to bust SQLAlchemy's identity map cache,
    # then reload fresh with eager-loaded emotions
    db.expire(entry)
    return await get_entry_by_id(db, entry_id, user_id)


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
    """Mark an entry finished: populate arc, thought, intensity; add any arc
    emotions not already tagged. Ownership is enforced by get_entry_by_id.
    """
    entry = await get_entry_by_id(db, entry_id, user_id)
    if not entry:
        return None

    # Canonicalize arc slugs so legacy inputs still land on the right emotion.
    start_slug = canonicalize(start_slug) or start_slug
    middle_slug = canonicalize(middle_slug) or middle_slug
    end_slug = canonicalize(end_slug) or end_slug

    previous_status = entry.status
    # A reread keeps its status: tracing its arc is not un-rereading it (#7).
    if entry.status != "reread":
        entry.status = "finished"
    entry.arc_start_emotion_id = start_slug
    entry.arc_middle_emotion_id = middle_slug
    entry.arc_end_emotion_id = end_slug
    entry.finish_thought = thought
    # The finish flow always tags its three beats, so the book has feelings and
    # the reader's final intensity stands.
    entry.intensity = intensity
    entry.finished_at = finished_today_if_open(previous_status, entry.finished_at)

    # Add arc emotions that weren't already tagged, but DO NOT overwrite the
    # per-emotion strengths the user set at creation (P2-4). New arc emotions
    # default to the overall finish intensity.
    existing_by_slug = {e.emotion_id: e for e in entry.emotions}
    for slug in {start_slug, middle_slug, end_slug}:
        if slug not in existing_by_slug:
            db.add(EntryEmotion(entry_id=entry.id, emotion_id=slug, strength=intensity))

    await db.flush()
    db.expire(entry)
    return await get_entry_by_id(db, entry_id, user_id)


async def delete_entry(db: AsyncSession, entry_id: uuid.UUID, user_id: uuid.UUID) -> bool:
    """Delete an entry. Returns True if deleted, False if not found."""
    entry = await get_entry_by_id(db, entry_id, user_id)
    if not entry:
        return False
    await db.delete(entry)
    await db.flush()
    return True
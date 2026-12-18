"""Library import: Goodreads / StoryGraph CSV export → entries (B2.7).

Cold-start path so a new user isn't staring at an empty shelf. Imported books
carry no emotions and no fabricated intensity — just title/author/isbn/status,
whatever real dates the export had, and the reader's own words and stars (G):
their review and private notes become the book's notes, and the star rating is
kept only to order "Sort your shelf". Deduped against the user's existing library.
"""

import csv
import html
import io
import re
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.book_entry import BookEntry
from app.schemas.entry import MAX_NOTES_CHARS
from app.services.book_identity import resolve_book
from app.services.book_search import normalize
from app.services.entry_service import ensure_first_read

# Goodreads "Exclusive Shelf" / StoryGraph "Read Status" → our status vocabulary.
_STATUS_MAP = {
    "read": "finished",
    "currently-reading": "reading",
    "currently reading": "reading",
    "to-read": "want_to_read",
    "to read": "want_to_read",
    # Set down, not finished: a book the reader stopped is not a book they read.
    "did-not-finish": "abandoned",
    "did not finish": "abandoned",
    "dnf": "abandoned",
}

# Goodreads lists the exclusive shelf among "Bookshelves" too; those aren't
# the reader's own shelves, so they are never offered as collections.
_STATUS_SHELVES = set(_STATUS_MAP) | {"currently reading"}

_DATE_FORMATS = ("%Y/%m/%d", "%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y")
MAX_IMPORT_BYTES = 5 * 1024 * 1024


def _parse_date(raw: str | None) -> date | None:
    s = (raw or "").strip()
    if not s:
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _clean_isbn(raw: str | None) -> str | None:
    if not raw:
        return None
    # Goodreads wraps ISBNs like ="9780..." — strip the spreadsheet armor.
    s = raw.strip().lstrip("=").strip('"').replace("-", "").replace(" ", "")
    return s[:13] if len(s) in (10, 13) and s.isalnum() else None


def _rating(raw: str | None) -> int | None:
    """Goodreads "My Rating" ("5", "5.0"; "0" = unrated) or StoryGraph "Star
    Rating" ("4.25"). Rounded to whole stars; None when unrated."""
    try:
        stars = round(float((raw or "").strip()))
    except ValueError:
        return None
    return stars if 1 <= stars <= 5 else None


def _plain(raw: str | None) -> str:
    """A Goodreads review is HTML: line breaks as <br/>, entities escaped."""
    text = re.sub(r"<br\s*/?>", "\n", raw or "", flags=re.I)
    return html.unescape(re.sub(r"<[^>]+>", "", text)).strip()


def _notes(review: str | None, private: str | None) -> str | None:
    parts = [p for p in (_plain(review), _plain(private)) if p]
    return "\n\n".join(parts)[:MAX_NOTES_CHARS] or None


def parse_import_csv(content: str) -> tuple[list[dict], list[str]]:
    """Parse a Goodreads or StoryGraph export. Returns (books, errors)."""
    errors: list[str] = []
    reader = csv.DictReader(io.StringIO(content))
    headers = {(h or "").strip() for h in (reader.fieldnames or [])}
    if not headers:
        return [], ["Empty or unreadable CSV."]

    is_goodreads = "Exclusive Shelf" in headers or "Book Id" in headers

    books: list[dict] = []
    for i, row in enumerate(reader, start=2):  # row 1 is the header
        try:
            if is_goodreads:
                title = (row.get("Title") or "").strip()
                author = (row.get("Author") or "").strip() or None
                isbn = _clean_isbn(row.get("ISBN13") or row.get("ISBN"))
                shelf = (row.get("Exclusive Shelf") or "read").strip().lower()
                finished = _parse_date(row.get("Date Read"))
                rating = _rating(row.get("My Rating"))
                notes = _notes(row.get("My Review"), row.get("Private Notes"))
                shelves = [s.strip() for s in (row.get("Bookshelves") or "").split(",")
                           if s.strip() and s.strip().lower() not in _STATUS_SHELVES]
            else:  # StoryGraph
                title = (row.get("Title") or "").strip()
                author = (row.get("Authors") or row.get("Author") or "").strip() or None
                isbn = _clean_isbn(row.get("ISBN/UID"))
                shelf = (row.get("Read Status") or "read").strip().lower()
                finished = _parse_date(row.get("Last Date Read"))
                rating = _rating(row.get("Star Rating"))
                notes = _notes(row.get("Review"), None)
                shelves = []

            if not title:
                continue

            status = _STATUS_MAP.get(shelf, "finished")
            books.append({
                "title": title[:300],
                "author": author[:200] if author else None,
                "isbn": isbn,
                "status": status,
                # Keep the real finish date (may be None). Deliberately NOT defaulted
                # to today — a book read years ago must not land in this month's calendar.
                "finished_at": finished if status == "finished" else None,
                # Stars for a book the reader never opened mean nothing here.
                "rating": rating if status != "want_to_read" else None,
                "notes": notes,
                "shelves": shelves,
            })
        except Exception as e:  # one bad row shouldn't sink the whole import
            errors.append(f"Row {i}: {e}")

    return books, errors


def _dedupe_keys(title: str | None, author: str | None, isbn: str | None) -> set[str]:
    keys = {f"t:{normalize(title or '')}|{normalize(author or '')}"}
    if isbn:
        keys.add(f"isbn:{isbn}")
    return keys


async def import_entries(db: AsyncSession, user_id, books: list[dict]) -> tuple[int, int, set, dict]:
    """Create entries for parsed books, skipping duplicates.

    Returns (imported, skipped, engaged_book_ids, shelves) — the book ids whose
    aggregates the caller should refresh post-commit (B8.3; only engaged
    statuses, a want_to_read carries no emotional data), and the reader's own
    shelves as {name: [entry]} for the collections offer.
    """
    result = await db.execute(
        select(BookEntry.id, BookEntry.title, BookEntry.author, BookEntry.isbn)
        .where(BookEntry.user_id == user_id)
    )
    # key -> the entry it belongs to, so a book already on the shelf still joins
    # its Goodreads shelf when that shelf becomes a collection.
    seen: dict[str, object] = {}
    for entry_id, title, author, isbn in result.all():
        for k in _dedupe_keys(title, author, isbn):
            seen[k] = entry_id

    imported = skipped = 0
    engaged_book_ids: set = set()
    shelves: dict[str, list[BookEntry]] = {}
    for b in books:
        keys = _dedupe_keys(b["title"], b["author"], b["isbn"])
        known = next((seen[k] for k in keys if k in seen), None)
        if known is not None:  # already in library, or a duplicate within this file
            skipped += 1
            for name in b.get("shelves") or ():
                shelves.setdefault(name, []).append(known)
            continue
        book = await resolve_book(db, b["title"], b["author"], b["isbn"])
        entry = BookEntry(
            user_id=user_id,
            book_id=book.id if book else None,
            title=b["title"],
            author=b["author"],
            isbn=b["isbn"],
            status=b["status"],
            finished_at=b["finished_at"],
            notes=b.get("notes"),
            imported_rating=b.get("rating"),
            # No feelings, so no intensity (entry_service.entry_intensity).
            emotions=[],
        )
        ensure_first_read(entry)
        db.add(entry)
        for name in b.get("shelves") or ():
            shelves.setdefault(name, []).append(entry)
        for k in keys:
            seen[k] = entry
        imported += 1
        if book and b["status"] != "want_to_read":
            engaged_book_ids.add(book.id)

    await db.flush()
    return imported, skipped, engaged_book_ids, shelves

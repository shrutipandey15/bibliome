"""Books for people without an account: which ones, and how they're found."""

import logging
import uuid

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.book import Book
from app.services.book_identity import resolve_book
from app.services.book_search import BookResult, _merge_and_rank, _search_local, search_books

logger = logging.getLogger("bibliome.public_books")

RESULTS = 8


def known_outside(book: Book) -> bool:
    """Has any outside source heard of this book? The catalog also holds whatever
    readers typed in by hand, which could be their own unpublished manuscript."""
    return bool(book.source != "user" or book.isbn_13 or book.isbn_10 or (book.details or {}).get("blurb"))


# The same rule, for the query.
_KNOWN_OUTSIDE = or_(Book.source != "user", Book.isbn_13.isnot(None), Book.isbn_10.isnot(None),
                     Book.details["blurb"].astext.isnot(None))


async def search_for_visitors(
    db: AsyncSession, query: str, everywhere: bool = False,
) -> list[tuple[uuid.UUID, BookResult]]:
    """(catalog id, result), best first. Every result has a page to open, so one
    from outside is put in the catalog here rather than in the background."""
    found = await _search_local(db, query, limit=RESULTS, where=_KNOWN_OUTSIDE)
    if everywhere:
        await db.commit()       # hand the connection back while others answer
        found = found + await search_books(query, max_results=RESULTS, store=False)
    out, seen = [], set()
    for r in _merge_and_rank(found, query, limit=RESULTS):
        book_id = r._book_id
        if book_id is None:
            try:
                async with db.begin_nested():
                    book = await resolve_book(db, r.title, r.author, r.isbn, r.cover_url, source=r._source)
            except IntegrityError:      # another search added it, or its ISBN, just now
                logger.info("Skipped %r: already being added", r.title)
                continue
            # Matched to a title a reader typed without an ISBN: still not public.
            if book is None or not known_outside(book):
                continue
            book_id = book.id
        if book_id not in seen:
            seen.add(book_id)
            out.append((book_id, r))
    return out

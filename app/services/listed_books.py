"""Which book pages we offer to search engines, and one address for each book.

A page earns it by saying something no other site does: how the book left our
readers (`open_web_feelings`, so 5+ readers and only feelings several share), or
a summary of our own (`Book.summary`).
Every other page is a blurb found elsewhere and says `noindex`: thousands of
those would sink the site, not lift it. All of them still open and still preview.
"""

import re
import time
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.book import Book
from app.models.book_entry import BookEntry
from app.services.aggregate_service import ENGAGED_STATUSES, open_web_feelings
from app.services.book_search import normalize
from app.services.public_books import known_outside

TTL = 600
# ponytail: per process and up to 10 minutes old. A reader who opts out is taken
# off the page itself at once; only the "offer it to Google" part can lag.
_cache: tuple[float, list[uuid.UUID]] | None = None


def same_book(title: str, author: str | None) -> tuple:
    """"Dracula" by Bram Stoker and "Dracula (Penguin Classics)" by "Stoker, Bram"
    are one book here. Only for choosing which page to offer: nothing is merged."""
    return normalize(re.sub(r"\s*\([^)]*\)\s*$", "", title)), frozenset(normalize(author or "").split())


async def listed_books(db: AsyncSession) -> list[uuid.UUID]:
    global _cache
    if _cache and time.monotonic() - _cache[0] < TTL:
        return _cache[1]
    readers = func.count(BookEntry.user_id.distinct())
    rows = (await db.execute(
        select(Book).join(BookEntry, BookEntry.book_id == Book.id)
        .where(BookEntry.status.in_(ENGAGED_STATUSES))
        .group_by(Book.id).having(readers >= get_settings().OPEN_WEB_MIN_READERS)
        .order_by(readers.desc(), Book.popularity.desc(), Book.id)
    )).scalars().all()
    ours = (await db.execute(select(Book).where(Book.summary.isnot(None)).order_by(Book.id))).scalars().all()
    out, seen = [], set()
    for book in [*ours, *rows]:
        key = same_book(book.title, book.author)
        if key in seen or not known_outside(book) or not (book.summary or await open_web_feelings(db, book.id)):
            continue
        seen.add(key)
        out.append(book.id)
    _cache = (time.monotonic(), out)
    return out

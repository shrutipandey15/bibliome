import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.middleware.auth import get_current_user
from app.middleware.rate_limit import RateLimiter
from app.models.book import Book
from app.models.book_aggregate import BookEmotionAggregate
from app.models.book_entry import BookEntry
from app.models.user import User
from app.schemas.aggregate import BookProfileResponse, BookProfileWithheld
from app.schemas.entry import TbrAdd
from app.services import book_details
from app.services.book_identity import resolve_book
from app.services.book_search import search_books
from app.utils.cache import book_search_cache

router = APIRouter(prefix="/books", tags=["books"])

search_limiter = RateLimiter(max_requests=30, window_seconds=60, prefix="book_search")
# Opening an unseen book asks several outside sources, so it gets its own budget.
about_limiter = RateLimiter(max_requests=40, window_seconds=60, prefix="book_about")


class BookSearchResult(BaseModel):
    title: str
    author: str | None
    cover_url: str | None
    isbn: str | None
    published_year: str | None
    description: str | None
    # From a "(Twisted, #1)" title suffix, kept out of the title (fix brief #15).
    series: str | None = None
    series_index: str | None = None


class BookSearchResponse(BaseModel):
    results: list[BookSearchResult]
    query: str
    cached: bool = False


@router.get("/search", response_model=BookSearchResponse)
async def search(
    q: str = Query(min_length=2, max_length=200),
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Smart book search: local catalog first, then external APIs.
    Results are merged, deduplicated, and ranked by relevance.
    Cached for 5 minutes per unique query.
    """
    await search_limiter.check(request)
    cache_key = q.lower().strip()
    cached = await book_search_cache.get(cache_key)
    if cached is not None:
        return BookSearchResponse(results=cached, query=q, cached=True)

    results = await search_books(q, db=db)
    serialized = [
        BookSearchResult(
            title=r.title,
            author=r.author,
            cover_url=r.cover_url,
            isbn=r.isbn,
            published_year=r.published_year,
            description=r.description,
            series=r.series,
            series_index=r.series_index,
        )
        for r in results
    ]
    await book_search_cache.set(cache_key, serialized)

    return BookSearchResponse(results=serialized, query=q, cached=False)


class BookRef(BaseModel):
    id: uuid.UUID


class BookAbout(BaseModel):
    id: uuid.UUID
    title: str
    author: str | None
    cover_url: str | None
    published_year: str | None
    blurb: str | None = None
    # Where the blurb came from, always shown beside it: "google" | "openlibrary".
    blurb_source: str | None = None
    blurb_url: str | None = None
    opening: str | None = None
    first_line: str | None = None
    preview_url: str | None = None
    preview_kind: str | None = None
    # False when a source was down, so "nothing here" isn't claimed as fact.
    complete: bool = True


@router.post("/resolve", response_model=BookRef)
async def resolve(
    data: TbrAdd,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The catalog id for a search result, so its page has an address. Search
    results have none: they are stored in the background, after the answer."""
    await about_limiter.check(request)
    book = await resolve_book(db, data.title, data.author, data.isbn, data.cover_url)
    if book is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="A title is needed")
    return BookRef(id=book.id)


@router.get("/{book_id}/about", response_model=BookAbout)
async def about(
    book_id: uuid.UUID,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The book itself, for any reader: its blurb and something to read from it.
    Slow the first time anyone opens a book; stored after that."""
    await about_limiter.check(request)
    book = await db.get(Book, book_id)
    if book is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")

    if not book_details.is_fresh(book):
        # Hand the connection back first: the pool is small, and this waits on
        # other people's servers. (expire_on_commit is off, so `book` stays readable.)
        await db.commit()
        found = await book_details.fetch_details(book)
        if not found["complete"]:
            # A source being down must not blank what an earlier visit found.
            found = {**(book.details or {}), **found}
        book.details, book.details_at = found, datetime.now(timezone.utc)

    d = dict(book.details or {})
    if not d.get("blurb") and book.description:
        # Search's short taste, which only ever comes from Google.
        d.update(blurb=book.description, blurb_source="google", blurb_url=None)
    return BookAbout(
        id=book.id, title=book.title, author=book.author, cover_url=book.cover_url,
        published_year=book.published_year,
        **{k: v for k, v in d.items() if k in BookAbout.model_fields},
    )


CONFIDENCE_LABELS = {
    "predicted": "predicted · no reader has confirmed this",
    "emerging": "early readings",
    "confirmed": "confirmed by readers",
}


@router.get(
    "/{book_id}/profile",
    response_model=BookProfileResponse | BookProfileWithheld,
)
async def book_profile(
    book_id: uuid.UUID,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """What this book does to readers in general (B8.6).

    Aggregate only — this never exposes which reader tagged what. Below the
    configured reader floor the profile is withheld entirely rather than
    coarsened, because with one or two readers there is nothing to coarsen: the
    "aggregate" would just be their own tagging.

    The reader's own shelf is the one exception — you may always see the profile
    of a book you have read, since your own data is most of what's in it.
    """
    await search_limiter.check(request)

    book = (await db.execute(select(Book).where(Book.id == book_id))).scalars().first()
    if book is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")

    agg = await db.get(BookEmotionAggregate, book_id)
    settings = get_settings()
    floor = settings.AGGREGATE_PUBLIC_MIN_READERS

    if agg is None or agg.reader_count < settings.AGGREGATE_EMERGING_MIN_READERS:
        return BookProfileWithheld(
            book_id=book.id, title=book.title, author=book.author,
            reason="No reader has tagged this book yet.",
            readers_needed=settings.AGGREGATE_EMERGING_MIN_READERS,
        )

    if agg.reader_count < floor:
        has_read_it = (await db.execute(
            select(BookEntry.id).where(
                BookEntry.book_id == book_id, BookEntry.user_id == current_user.id
            ).limit(1)
        )).scalars().first()
        if not has_read_it:
            return BookProfileWithheld(
                book_id=book.id, title=book.title, author=book.author,
                reason=(
                    "Too few readers have tagged this book to describe it without "
                    "identifying them. Be one of the first to confirm it."
                ),
                readers_needed=floor - agg.reader_count,
            )

    return BookProfileResponse(
        book_id=book.id,
        title=book.title,
        author=book.author,
        reader_count=agg.reader_count,
        emotion_profile=agg.emotion_profile,
        verdict_profile=agg.verdict_profile,
        dnf_rate=agg.dnf_rate,
        confidence=agg.confidence,
        confidence_label=CONFIDENCE_LABELS.get(agg.confidence, agg.confidence),
        source=agg.source,
        updated_at=agg.updated_at,
    )

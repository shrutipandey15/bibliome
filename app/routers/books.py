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
from app.models.user import User
from app.schemas.aggregate import BookProfileResponse, BookProfileWithheld
from app.schemas.entry import TbrAdd
from app.services import book_details
from app.services.aggregate_service import open_web_feelings
from app.services.book_identity import resolve_book
from app.services.book_search import search_books
from app.services.listed_books import listed_books
from app.services.public_books import known_outside, search_for_visitors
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
    # Where the blurb came from, always shown beside it: "google" | "openlibrary",
    # or "bibliome" for our own summary.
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
        await book_details.refresh(db, book)
    return _about(book)


def _about(book: Book) -> BookAbout:
    d = dict(book.details or {})
    if not book_details.is_english(d.get("blurb")):
        d.update(blurb=None, blurb_source=None, blurb_url=None)
    if not d.get("blurb") and book.description and book_details.is_english(book.description):
        # Search's short taste, which only ever comes from Google.
        d.update(blurb=book.description, blurb_source="google", blurb_url=None)
    if book.summary:
        d.update(blurb=book.summary, blurb_source="bibliome", blurb_url=None)
    return BookAbout(
        id=book.id, title=book.title, author=book.author, cover_url=book.cover_url,
        published_year=book.published_year,
        **{k: v for k, v in d.items() if k in BookAbout.model_fields},
    )


# ── Without an account ──
#
# Books are open, people are private (docs/open-access-plan.md, frontend repo).
# These answer with facts about a book. The one thing in them that comes from
# readers is `feelings`: names only, never from a reader who opted out, and only
# once enough of them share one (open_web_feelings). Never a count, and never a title someone
# typed in by hand. Their own routes
# and shapes rather than an optional user on the ones above, so a field added
# for members can't reach the open web by accident.

public_router = APIRouter(prefix="/public/books", tags=["public-books"])

public_read_limiter = RateLimiter(max_requests=60, window_seconds=60, prefix="pub_books")
# Asking outside sources is what costs: per visitor, and for all of them together,
# so no crawl of our pages becomes a crawl of Open Library.
public_ask_limiter = RateLimiter(max_requests=30, window_seconds=3600, prefix="pub_books_ask")
public_ask_budget = RateLimiter(max_requests=200, window_seconds=3600, prefix="pub_books_ask_all")


async def _may_ask(request: Request) -> bool:
    try:
        await public_ask_limiter.check(request)
        await public_ask_budget.check_key("all")
        return True
    except HTTPException:
        return False


class PublicBook(BaseModel):
    id: uuid.UUID
    title: str
    author: str | None
    cover_url: str | None
    published_year: str | None


class PublicAbout(BookAbout):
    feelings: list[str] = []
    # May search engines list this page? (listed_books.py)
    listed: bool = False


async def public_book(db: AsyncSession, book_id: uuid.UUID, before=None) -> PublicAbout | None:
    """What anyone may see of a book, or None. `before(book)` runs once it is
    known to be public, to fetch what is missing."""
    book = await db.get(Book, book_id)
    # A title only a reader ever typed is that reader's, so it isn't here.
    if book is None or not known_outside(book):
        return None
    if before:
        await before(book)
    out = PublicAbout(**_about(book).model_dump(), feelings=await open_web_feelings(db, book.id))
    out.listed = bool(out.feelings or book.summary) and book.id in await listed_books(db)
    if book.details is None:
        out.complete = False        # never asked: "no blurb" would be a claim
    return out


class PublicSearch(BaseModel):
    results: list[PublicBook]
    # False: only our own catalog answered, so "nothing" may not mean nothing.
    everywhere: bool


@public_router.get("/search", response_model=PublicSearch)
async def public_search(
    q: str = Query(min_length=2, max_length=200),
    everywhere: bool = False,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
):
    """Our own catalog as the visitor types; outside sources when they press
    search, and while the budget lasts."""
    await public_read_limiter.check(request)
    asked = everywhere and await _may_ask(request)
    found = await search_for_visitors(db, q, everywhere=asked)
    return PublicSearch(everywhere=asked, results=[
        PublicBook(id=book_id, title=r.title, author=r.author, cover_url=r.cover_url,
                   published_year=r.published_year)
        for book_id, r in found
    ])


@public_router.get("/{book_id}", response_model=PublicAbout)
async def public_about(
    book_id: uuid.UUID,
    request: Request = None,
    db: AsyncSession = Depends(get_db),
):
    await public_read_limiter.check(request)

    async def fetch(book: Book):
        if not book_details.is_fresh(book) and await _may_ask(request):
            await book_details.refresh(db, book)

    out = await public_book(db, book_id, before=fetch)
    if out is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Book not found")
    return out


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

    No exception for readers with the book on their shelf. There was one, and it
    was the leak: tapping "Want to read" on a one-reader book showed that reader's
    feelings. Even an honest second reader could subtract their own. A reader's own
    feelings are on their own page for the book.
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
        return BookProfileWithheld(
            book_id=book.id, title=book.title, author=book.author,
            reason="Too few readers have tagged this book to describe it without identifying them.",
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

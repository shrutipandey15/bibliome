"""/books/:id as a real page: its own title, preview and text in the HTML.

The same trick as the share links (og.py): the app's own shell with the words put
in before it is sent, for link previews and the crawlers that run no JavaScript.
The app then starts on top of it, from the details embedded at the end, so a
reader doesn't wait for them twice. nginx sends /books/ and /sitemap-books.xml here.

It never asks an outside source: a crawl of our pages must not become a crawl of
Open Library. A book nobody has opened yet is just its title until the app asks.
"""

import html
import json
import re
import uuid

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.rate_limit import RateLimiter
from app.models.book import Book
from app.routers.books import PublicAbout, public_book
from app.routers.og import GENERIC_ALT, GENERIC_IMAGE, SITE, _render
from app.services import book_details
from app.services.listed_books import listed_books
from app.utils.emotions import EMOTIONS_BY_SLUG

router = APIRouter(tags=["book-pages"])

page_limiter = RateLimiter(max_requests=120, window_seconds=60, prefix="book-page")

SOURCES = {"google": "Google Books", "openlibrary": "Open Library"}


def _e(s: str) -> str:
    return html.escape(s, quote=True)


def _https(url: str | None) -> str | None:
    return url if url and url.startswith("https://") else None


def _paragraphs(text: str) -> str:
    return "".join(f"<p>{_e(p.strip())}</p>" for p in re.split(r"\n\s*\n", text) if p.strip())


def _short(text: str, limit: int = 155) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:.–—-") + "…"


def _json(data) -> str:
    """JSON that can sit inside a <script>: nothing in it can close the tag."""
    return json.dumps(data, ensure_ascii=False).replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")


def _title(b: PublicAbout) -> str:
    """Said the same way by the app (AboutBookPage.jsx): Google reads both."""
    return f"{b.title}{f' by {b.author}' if b.author else ''} — Bibliome"


def _description(b: PublicAbout) -> str:
    return _short(b.blurb) if b.blurb else \
        f"{b.title}{f' by {b.author}' if b.author else ''} on Bibliome, where readers say what a book did to them, not how many stars it gets."


def _body(b: PublicAbout) -> str:
    """The app's own markup (VisitorBookPage), so nothing moves when it starts.
    Its buttons are links here, which work before it does."""
    section = '<section class="bk-section"><h2 class="bk-label">{}</h2>{}</section>'
    cover = _https(b.cover_url)
    parts = [
        '<div data-static class="bk"><header class="bk-topbar vb-bar"><a class="vb-mark" href="/">Biblio<em>me</em></a>'
        '<nav class="vb-nav"><a class="bk-link vb-wide" href="/echoes">Echoes</a><a class="bk-link" href="/books">Search</a><a class="bk-link" href="/login">Sign in</a>'
        '<a class="btn primary" href="/login?mode=register">Begin →</a>'
        '<span class="theme-toggle" style="visibility:hidden"></span></nav></header>'
        '<main class="bk-main"><div class="bk-side"><header class="bk-header">'
        '<span class="cover bk-cover" style="--cv-color:var(--accent)">',
        f'<img class="cover-img" src="{_e(cover)}" alt="" />' if cover else "",
        f'</span><div class="bk-headtext"><h1 class="bk-title" style="font-size:{28 if len(b.title) > 14 else 40}px">{_e(b.title)}</h1>',
        f'<div class="bk-author">{_e(b.author)}</div>' if b.author else "",
        f'<div class="bk-dateline">{_e(b.published_year)}</div>' if b.published_year else "",
        '</div></header><div class="bk-actions ab-actions"><a class="btn primary" href="/login?mode=register">Want to read</a>'
        '<a class="btn secondary" href="/reading-dna">I’ve read it</a>'
        '<p class="bk-muted bk-small">Want to read needs a free account. A book you’ve read can be logged without one.</p></div>'
        '</div><div class="bk-body">',
    ]
    if b.blurb:
        source, link = SOURCES.get(b.blurb_source or ""), _https(b.blurb_url)
        credit = f'<a href="{_e(link)}" rel="noopener noreferrer">{source}</a>' if source and link else source
        parts.append(section.format("What it’s about", f'<div class="bk-notes">{_paragraphs(b.blurb)}</div>'
                     + (f'<p class="bk-muted bk-small">From {credit}</p>' if credit
                        else '<p class="bk-muted bk-small">Written for Bibliome</p>' if b.blurb_source == "bibliome" else "")))
    phrases = [EMOTIONS_BY_SLUG[s]["phrase"] for s in b.feelings if s in EMOTIONS_BY_SLUG]
    if phrases:
        chips = "".join(f'<span class="bk-tag">{_e(p)}</span>' for p in phrases)
        parts.append(section.format("How it left readers", f'<div class="bk-chips">{chips}</div>'
                                    '<p class="bk-muted bk-small">Named by several readers here</p>'))
    if b.opening:
        parts.append('<section class="bk-line"><h2 class="bk-label">How it opens</h2>'
                     f'<div class="bk-notes">{_paragraphs(b.opening)}</div><p class="bk-muted bk-small">Public domain text</p></section>')
    elif b.first_line:
        parts.append(f'<section class="bk-line"><h2 class="bk-label">The first line</h2><p class="bk-quote ab-first">{_e(b.first_line)}</p>'
                     '<p class="bk-muted bk-small">As recorded by Open Library</p></section>')
    parts.append("</div></main></div>")
    return "".join(parts)


def _json_ld(b: PublicAbout, url: str) -> str:
    data = {"@context": "https://schema.org", "@type": "Book", "name": b.title, "url": url}
    if b.author:
        data["author"] = {"@type": "Person", "name": b.author}
    if b.published_year:
        data["datePublished"] = b.published_year
    if _https(b.cover_url):
        data["image"] = b.cover_url
    return f'<script type="application/ld+json">{_json(data)}</script>'


@router.api_route("/books/", methods=["GET", "HEAD"], include_in_schema=False)
async def search_page():
    return RedirectResponse("/books", status_code=301)


@router.api_route("/books/{book_id}", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
@router.api_route("/books/{book_id}/", methods=["GET", "HEAD"], response_class=HTMLResponse, include_in_schema=False)
async def book_page(book_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    await page_limiter.check(request)
    try:
        book = await public_book(db, uuid.UUID(book_id))
    except ValueError:
        book = None
    if book is None:
        # A true 404, but one the app still opens on: a member may have this book
        # on their own shelf, typed by hand, and only the app knows who is asking.
        return _render("No such book — Bibliome", "We don’t have that book.", f"{SITE}/books",
                       og_type="website", status=404, shell="book.html")
    url = f"{SITE}/books/{book.id}"
    cover = _https(book.cover_url)
    # Never fetched, or due again: let the app ask, or these would never be refreshed.
    embed = f'<script type="application/json" id="book-data">{_json(book.model_dump(mode="json"))}</script>' \
        if book_details.is_fresh(await db.get(Book, book.id)) else ""
    return _render(
        _title(book), _description(book), url,
        image=cover or GENERIC_IMAGE, alt=f"Cover of {book.title}" if cover else GENERIC_ALT,
        image_type=None if cover else "image/png", og_type="book", listed=book.listed,
        extra_head=_json_ld(book, url), root=_body(book), after_root=embed, shell="book.html",
    )


@router.api_route("/sitemap-books.xml", methods=["GET", "HEAD"], include_in_schema=False)
async def sitemap(request: Request, db: AsyncSession = Depends(get_db)):
    await page_limiter.check(request)
    urls = "".join(f"<url><loc>{SITE}/books/{i}</loc></url>" for i in (await listed_books(db))[:50000])
    return Response(
        f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>',
        media_type="application/xml", headers={"Cache-Control": "public, max-age=3600"})

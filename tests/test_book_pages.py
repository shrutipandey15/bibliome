"""/books/:id as a page of its own, and which of them search engines may list."""

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.routers import book_pages, og
from app.routers import books as routes
from app.services import listed_books
from tests.test_og_head import SHELL
from tests.test_public_books import _book, _readers
from tests.test_book_aggregates import _auth, _entry


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for lim in (routes.public_read_limiter, book_pages.page_limiter):
        lim._hits.clear()
    monkeypatch.setattr(listed_books, "_cache", None)
    monkeypatch.setattr(listed_books, "TTL", 0)
    monkeypatch.setattr(og, "_index_html", lambda name="index.html": SHELL)


DETAILS = {"blurb": "A count.\n\nA castle & <b>teeth</b> </script><script>alert(1)</script>.", "blurb_source": "openlibrary",
           "blurb_url": "javascript:alert(1)", "complete": True}


async def test_the_page_carries_its_own_words_and_none_of_them_can_run(client, db):
    book = await _book(db, 'Dracula "<img src=x>"', "Bram Stoker", published_year="1897", details=DETAILS,
                       details_at=datetime.now(timezone.utc),
                       cover_url="https://covers.example/1.jpg")
    r = await client.get(f"/books/{book.id}")
    assert r.status_code == 200
    page = r.text
    assert page.count("<title>") == 1 and "by Bram Stoker — Bibliome</title>" in page
    assert f'<link rel="canonical" href="https://bibliome.app/books/{book.id}" />' in page
    assert '<meta property="og:image" content="https://covers.example/1.jpg" />' in page
    assert "og:image:width" not in page
    assert "<p>A count.</p>" in page and "/assets/index-abc123.js" in page
    assert "<img src=x>" not in page and "<script>alert(1)" not in page and "javascript:" not in re.sub(r"<script type=.*?</script>", "", page)
    # No reader has said anything: it opens and previews, but isn't offered.
    assert 'content="noindex, follow"' in page
    data = json.loads(re.search(r'id="book-data">(.*?)</script>', page).group(1))
    assert data == (await client.get(f"/api/public/books/{book.id}")).json()
    ld = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', page).group(1))
    assert ld["@type"] == "Book" and "aggregateRating" not in ld


async def test_unknown_and_typed_by_hand_are_the_same_404(client, db):
    h = await _auth(client, "pages1@example.com", "pagesone")
    mine = await _entry(client, h, title="My Unpublished Memoir", author="Me Myself")
    for bad in (uuid.uuid4(), "not-an-id", mine["book_id"]):
        r = await client.get(f"/books/{bad}")
        assert r.status_code == 404
        assert "Memoir" not in r.text and "noindex" in r.text and "/assets/index-abc123.js" in r.text
    assert (await client.head(f"/books/{uuid.uuid4()}")).status_code == 404
    assert (await client.get("/books/", follow_redirects=False)).headers["location"] == "/books"


async def test_a_page_never_asks_outside_sources(client, db, monkeypatch):
    async def boom(*a):
        raise AssertionError("asked")
    monkeypatch.setattr(routes.book_details, "refresh", boom)
    book = await _book(db, "Dracula", "Bram Stoker")
    r = await client.get(f"/books/{book.id}")
    assert r.status_code == 200 and "book-data" not in r.text      # the app asks instead


async def test_listed_once_readers_have_spoken_and_one_address_per_book(client, db):
    book = await _book(db, "The Vegetarian", "Han Kang")
    twin = await _book(db, "The Vegetarian (Picador Classics)", "Kang, Han")
    await _book(db, "Dracula", "Bram Stoker")
    hs = await _readers(client, book, 5)
    for h in hs:
        await _entry(client, h, title=twin.title, author=twin.author, emotions=[{"emotion_id": "haunted", "strength": 9}])
    [h, *_] = await _readers(client, book, 1, start=9)          # one more here than on its twin
    sitemap = (await client.get("/sitemap-books.xml")).text
    assert re.findall(r"<loc>(.*?)</loc>", sitemap) == [f"https://bibliome.app/books/{book.id}"]
    page = (await client.get(f"/books/{book.id}")).text
    assert 'content="index, follow"' in page and "a scene keeps coming back to me" in page
    assert (await client.get(f"/api/public/books/{book.id}")).json()["listed"] is True
    assert 'content="noindex, follow"' in (await client.get(f"/books/{twin.id}")).text
    for h in hs[:2]:
        await client.patch("/api/user/settings", json={"feelings_public": False}, headers=h)
    assert 'content="noindex, follow"' in (await client.get(f"/books/{book.id}")).text
    assert "<loc>" not in (await client.get("/sitemap-books.xml")).text


def test_nginx_keeps_the_search_page_out_of_the_book_page_proxy():
    """Without an exact match nginx sends /books to /books/, which we send back."""
    conf = (Path(__file__).parent.parent / "deploy/bibliome.nginx.conf").read_text()
    assert "location ^~ /books/ {" in conf and "location = /books {" in conf


def test_nginx_answers_an_unknown_address_with_a_404_but_not_the_apps_own():
    conf = (Path(__file__).parent.parent / "deploy/bibliome.nginx.conf").read_text()
    assert "try_files $uri $uri/ =404;" in conf and "error_page 404 /index.html;" in conf
    routes = [re.compile(r) for r in re.findall(r"location ~ (\^/\S+) \{", conf)]
    app = ["/login", "/reset-password", "/privacy", "/terms", "/dna", "/sort", "/me", "/settings", "/admin",
           "/echoes", "/resonance", "/resonance/abc", "/journal", "/journal/2026-12-27", "/collections",
           "/collections/join/tok", "/collections/1/discussion/2", "/book/abc", "/u/shruti", "/digest/2026-W52"]
    for path in app:
        assert any(r.search(path) for r in routes), path
    for path in ["/nope", "/login-help", "/archetypes/nope", "/mean", "/user"]:
        assert not any(r.search(path) for r in routes), path

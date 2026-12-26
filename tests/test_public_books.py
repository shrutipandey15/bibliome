"""Search and book pages without an account: open for books, closed for readers."""

import uuid

import httpx
import pytest
from sqlalchemy import text

from app.models.book import Book
from app.routers import books as routes
from app.services import book_details, public_books
from app.services.book_search import BookResult, _merge_and_rank, _search_openlibrary, normalize
from tests.test_book_aggregates import _auth, _entry


@pytest.fixture(autouse=True)
def _fresh_limits(monkeypatch):
    for lim in (routes.public_read_limiter, routes.public_ask_limiter, routes.public_ask_budget):
        lim._hits.clear()

    async def nobody(query, max_results=8, store=True):
        return []

    monkeypatch.setattr(public_books, "search_books", nobody)


async def _book(db, title, author="A. Writer", source="openlibrary", **kw):
    await db.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    book = Book(title=title, author=author, source=source, title_normalized=normalize(title),
                author_normalized=normalize(author), **kw)
    db.add(book)
    await db.commit()
    return book


async def _titles(client, q, **params):
    r = await client.get("/api/public/books/search", params={"q": q, **params})
    assert r.status_code == 200, r.text
    return [b["title"] for b in r.json()["results"]]


async def test_a_title_only_a_reader_typed_is_not_public(client, db):
    h = await _auth(client, "pub1@example.com", "pubone")
    entry = await _entry(client, h, title="My Unpublished Memoir", author="Me Myself")
    assert await _titles(client, "unpublished memoir") == []
    assert await _titles(client, "unpublished memoir", everywhere=True) == []
    r = await client.get(f"/api/public/books/{entry['book_id']}")
    assert r.status_code == 404


async def _readers(client, book, count, start=0, feelings=("haunted",), yes=None, others=2):
    """`count` readers who felt `feelings` about the book, with `others` more books."""
    out = []
    for n in range(start, start + count):
        h = await _auth(client, f"pubr{n}@example.com", f"pubreader{n}")
        if yes is not None:
            assert (await client.patch("/api/user/settings", json={"feelings_public": yes}, headers=h)).status_code == 200
        await _entry(client, h, title=book.title, author=book.author,
                     emotions=[{"emotion_id": f, "strength": 9} for f in feelings])
        for i in range(others):
            await _entry(client, h, title=f"Other Book {i}", author="Someone Else")
        out.append(h)
    return out


async def _feelings(client, book):
    body = (await client.get(f"/api/public/books/{book.id}")).json()
    assert set(body) == set(routes.PublicAbout.model_fields)
    return body["feelings"]


async def test_feelings_need_five_readers_and_three_who_share_one_and_opting_out_works(client, db):
    book = await _book(db, "The Vegetarian", "Han Kang")
    await _readers(client, book, 3, feelings=("haunted", "grief"))
    await _readers(client, book, 1, start=3, feelings=("haunted", "rage"))
    assert await _feelings(client, book) == []                    # four
    await _readers(client, book, 1, start=11, yes=False)          # said no
    await _readers(client, book, 1, start=12, others=0)           # an account with one book
    assert await _feelings(client, book) == []
    [h] = await _readers(client, book, 1, start=4)
    assert await _feelings(client, book) == ["haunted", "grief"]  # rage was one reader's
    await client.patch("/api/user/settings", json={"feelings_public": False}, headers=h)
    assert await _feelings(client, book) == []                    # at once
    await client.patch("/api/user/settings", json={"feelings_public": True}, headers=h)
    assert await _feelings(client, book) == ["haunted", "grief"]


async def test_members_routes_stay_closed(client, db):
    book = await _book(db, "The Vegetarian", "Han Kang")
    assert (await client.get(f"/api/books/{book.id}/profile")).status_code in (401, 403)
    assert (await client.get("/api/books/search", params={"q": "vegetarian"})).status_code in (401, 403)


async def test_visits_are_daily_totals_and_nothing_else(client, db):
    from app.models.card import CardCount
    from app.models.user import User
    from sqlalchemy import select, update
    browser = {"user-agent": "Mozilla/5.0 (X11; Linux x86_64) Firefox/140.0"}
    async def count(what, page, ua=browser):
        return (await client.post("/api/public/counts", json={"what": what, "page": page}, headers=ua)).status_code
    assert [await count("visit", "book"), await count("visit", "book"), await count("form_shown", "book")] == [204] * 3
    assert await count("guest_log", "dna") == 204                 # a book logged without an account
    assert await count("visit", "book", {"user-agent": "Googlebot/2.1"}) == 204
    assert await count("visit", "dracula") == 422                 # a fixed list, so nothing can leak in
    r = await client.post("/api/auth/register", json={"email": "v@example.com", "password": "hunter2pass", "via": "dna"})
    h = {"Authorization": f"Bearer {r.json()['access_token']}"}
    assert (await client.get("/api/admin/events", headers=h)).status_code == 403
    await db.execute(update(User).values(is_admin=True))
    await db.commit()
    web = (await client.get("/api/admin/events", headers=h)).json()["web"]
    assert web == {"visit": {"book": 2}, "form_shown": {"book": 1}, "guest_log": {"dna": 1}, "signup": {"dna": 1}}
    assert {c.name for c in CardCount.__table__.columns} == {"day", "metric", "key", "n"}


async def test_searching_everywhere_gives_every_result_a_page(client, db, monkeypatch):
    async def outside(query, max_results=8, store=True):
        assert store is False
        return [BookResult(title="Piranesi", author="Susanna Clarke", cover_url=None, isbn="9781635575637",
                           published_year="2020", description=None, _source="openlibrary")]

    assert await _titles(client, "piranesi") == []
    monkeypatch.setattr(public_books, "search_books", outside)
    r = (await client.get("/api/public/books/search", params={"q": "piranesi", "everywhere": True})).json()
    assert r["everywhere"] is True
    [found] = r["results"]
    assert (await client.get(f"/api/public/books/{found['id']}")).json()["title"] == "Piranesi"
    again = (await client.get("/api/public/books/search", params={"q": "piranesi", "everywhere": True})).json()
    assert [b["id"] for b in again["results"]] == [found["id"]]


async def test_past_the_budget_pages_still_open_from_what_we_have(client, db, monkeypatch):
    calls = []

    async def fetch(book):
        calls.append(book.title)
        return {"blurb": "A blurb.", "blurb_source": "openlibrary", "complete": True}

    monkeypatch.setattr(book_details, "fetch_details", fetch)
    monkeypatch.setattr(routes.public_ask_budget, "max_requests", 1)
    first, second = await _book(db, "First Book"), await _book(db, "Second Book")
    assert (await client.get(f"/api/public/books/{first.id}")).json()["blurb"] == "A blurb."
    late = await client.get(f"/api/public/books/{second.id}")
    assert late.status_code == 200
    assert late.json()["blurb"] is None and late.json()["complete"] is False
    assert (await client.get(f"/api/public/books/{first.id}")).json()["blurb"] == "A blurb."
    assert calls == ["First Book"]
    r = (await client.get("/api/public/books/search", params={"q": "second book", "everywhere": True})).json()
    assert r["everywhere"] is False and [b["title"] for b in r["results"]][0] == "Second Book"


async def test_unknown_book_is_a_404(client):
    assert (await client.get(f"/api/public/books/{uuid.uuid4()}")).status_code == 404


async def test_an_author_finds_their_books_and_small_words_find_nothing(client, db):
    await _book(db, "The Goldfinch", "Donna Tartt")
    await _book(db, "The Old Man and the Sea", "Ernest Hemingway")
    assert await _titles(client, "donna tartt") == ["The Goldfinch"]
    assert await _titles(client, "the master and margarita") == []


def test_books_sharing_a_title_keep_the_order_their_source_gave():
    def r(author, rank, source="local", cover="c"):
        return BookResult(title="The Master and Margarita", author=author, cover_url=cover, isbn=None,
                          published_year=None, description=None, _source=source, _rank=rank)
    out = _merge_and_rank([r("Edward Kemp", 99), r("Edward Kemp", 2, "openlibrary"),
                           r("Mikhail Bulgakov", 0, "openlibrary")], "the master and margarita")
    assert [b.author for b in out] == ["Mikhail Bulgakov", "Edward Kemp"]


async def test_a_translated_book_is_named_as_it_was_searched_for():
    """Open Library files it under the original title, which an English search
    neither scores nor recognises."""
    doc = {"title": "Мастер и Маргарита", "author_name": ["Михаил Булгаков"], "cover_i": 1,
           "editions": {"docs": [{"title": "The Master & Margarita", "language": ["eng"], "cover_i": 2}]}}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"docs": [doc]}))
    async with httpx.AsyncClient(transport=transport) as c:
        [found] = await _search_openlibrary(c, "the master and margarita")
        assert (found.title, found.cover_url[-8:]) == ("The Master and Margarita", "/2-M.jpg"[-8:])
        [found] = await _search_openlibrary(c, "мастер и маргарита")
        assert found.title == "Мастер и Маргарита"

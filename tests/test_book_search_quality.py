"""Book search quality (fix brief #13, #14, #15). No network: the external
sources are stubbed with results shaped like the ones the brief describes."""

import pytest

from app.services import book_search as bs
from app.services.book_search import BookResult, _merge_and_rank

pytestmark = pytest.mark.asyncio


def R(title, author, cover=None, isbn=None, source="openlibrary"):
    return BookResult(title=title, author=author, cover_url=cover, isbn=isbn,
                      published_year=None, description=None, _source=source)


# ── #13: a title alone finds the book ────────────────────────────────────────

async def test_title_alone_is_not_answered_from_the_local_catalog_only(db, monkeypatch):
    """The catalog fills with every past search's results. Once it held three
    other 'The Guest List's, search stopped asking the outside sources for that
    title at all, so Lucy Foley's — never stored locally — could not be found
    without her name in the query."""
    from sqlalchemy import text

    from app.models.book import Book
    # As in production (migration b4c5d6e7f8a9): the catalog's fuzzy match needs it.
    await db.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
    for author in ("Fern Michaels", "Melissa Hill", "Jo Smith"):
        db.add(Book(title="The Guest List", author=author, title_normalized="the guest list",
                    author_normalized=bs.normalize(author), source="openlibrary"))
    await db.commit()

    async def google(client, q, limit=8):
        return []

    async def ol(client, q, limit=5):
        return [R("The Guest List", "Lucy Foley", cover="https://covers.openlibrary.org/b/id/1-M.jpg")]

    monkeypatch.setattr(bs, "_search_google", google)
    monkeypatch.setattr(bs, "_search_openlibrary", ol)
    results = await bs.search_books("The Guest List", db=db)
    assert ("The Guest List", "Lucy Foley") in [(r.title, r.author) for r in results]


# ── #14: noise ───────────────────────────────────────────────────────────────

def test_1984_puts_the_original_first_without_guides_or_doubled_names():
    results = _merge_and_rank([
        R("SparkNotes for 1984 by George Orwell", "Spark Publishing", cover="https://x/1.jpg"),
        R("1984 (Large Print)", "George Orwell", cover="https://x/2.jpg", source="google"),
        R("1984", "George George Orwell", source="google"),
        R("1984 Study Guide", "Course Hero", cover="https://x/3.jpg"),
        R("1984", "George Orwell", cover="https://x/4.jpg"),
        R("Animal Farm / Nineteen Eighty-Four", "George Orwell", cover="https://x/5.jpg"),
    ], "1984")
    titles = [(r.title, r.author) for r in results]
    assert titles[0] == ("1984", "George Orwell")
    assert not any("sparknotes" in t.lower() or "study guide" in t.lower() for t, _ in titles)
    assert not any("large print" in t.lower() for t, _ in titles)
    assert not any(a == "George George Orwell" for _, a in titles)
    assert results[0].cover_url        # the merged editions keep a cover


def test_author_names_lose_a_doubled_word_only():
    assert bs.clean_author("George George Orwell") == "George Orwell"
    assert bs.clean_author("Ford Madox Ford") == "Ford Madox Ford"
    assert bs.clean_author(None) is None


# ── #15: series suffixes and covers ──────────────────────────────────────────

def test_series_suffix_becomes_series_metadata():
    for raw, title, series, n in [
        ("Twisted Love (Twisted, #1)", "Twisted Love", "Twisted", "1"),
        ("The Hero of Ages (Mistborn #3)", "The Hero of Ages", "Mistborn", "3"),
        ("A Court of Thorns and Roses (A Court of Thorns and Roses, #1)",
         "A Court of Thorns and Roses", "A Court of Thorns and Roses", "1"),
        ("Circe", "Circe", None, None),
    ]:
        r = _merge_and_rank([R(raw, "A")], title)[0]
        assert (r.title, r.series, r.series_index) == (title, series, n), raw


def test_a_book_with_an_isbn_and_no_cover_falls_back_to_open_library():
    r = _merge_and_rank([R("Forty Rules of Love", "Elif Shafak", isbn="9780143118527", source="google")],
                        "Forty Rules of Love")[0]
    assert r.cover_url == "https://covers.openlibrary.org/b/isbn/9780143118527-M.jpg?default=false"


async def test_an_entry_saved_without_a_cover_takes_the_catalogs(client):
    from app.database import async_session
    from app.models.book import Book
    async with async_session() as s:
        s.add(Book(title="The Hero of Ages", author="Brandon Sanderson", title_normalized="the hero of ages",
                   author_normalized="brandon sanderson", cover_url="https://covers.openlibrary.org/b/id/9-M.jpg",
                   source="openlibrary"))
        await s.commit()
    await client.post("/api/auth/register", json={"email": "cv@example.com", "username": "cover", "password": "hunter2pass"})
    tok = (await client.post("/api/auth/login", json={"email": "cv@example.com", "password": "hunter2pass"})).json()["access_token"]
    r = await client.post("/api/entries", headers={"Authorization": f"Bearer {tok}"},
                          json={"title": "The Hero of Ages", "author": "Brandon Sanderson"})
    assert r.json()["cover_url"] == "https://covers.openlibrary.org/b/id/9-M.jpg"


# ── fix brief 2, #37: a title the source cut short ───────────────────────────

def test_a_title_cut_inside_its_brackets_is_closed():
    """Open Library's own record is "Divergent / Insurgent / Allegiant / Four (4
    Volumes" — cut at the source. Picked from search, that is what got saved."""
    (r,) = _merge_and_rank([R("Divergent / Insurgent / Allegiant / Four (4 Volumes", "Veronica Roth")],
                           "divergent insurgent")
    assert r.title == "Divergent / Insurgent / Allegiant / Four (4 Volumes)"
    for whole in ("Four (4 Volumes)", "Dune [Deluxe]", "Twisted Love"):
        assert bs.close_brackets(whole) == whole
    assert bs.close_brackets("A [Box (Set") == "A [Box (Set)]"
    assert bs.close_brackets("Odd ) one") == "Odd ) one"     # a stray closer is left alone


# ── An English title wears its English cover ─────────────────────────────────

def _cover(i):
    return f"https://covers.openlibrary.org/b/id/{i}-M.jpg"


async def _ol(*docs):
    import httpx
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"docs": list(docs)}))
    async with httpx.AsyncClient(transport=transport) as client:
        return await bs._search_openlibrary(client, "q")


THRESHING = {
    "title": "Threshing Day", "author_name": ["Rebecca Yarros"], "cover_i": 1, "isbn": ["9788542200000"],
    "editions": {"docs": [{"title": "Threshing Day (Wing and Claw Collection)", "cover_i": 2,
                           "isbn": ["9781682818084"]}]},
}


async def test_the_english_edition_gives_the_cover_and_isbn():
    [r] = await _ol(THRESHING)
    assert (r.cover_url, r.isbn) == (_cover(2), "9781682818084")


async def test_a_translation_or_a_retitled_edition_is_not_used():
    for ed in ({"title": "Bai nian gu du", "language": ["chi"], "cover_i": 9},
               {"title": "One Hundred Years of Solitude", "language": ["eng"], "cover_i": 9}):
        [r] = await _ol({"title": "Cien años de soledad", "author_name": ["Gabriel García Márquez"],
                         "cover_i": 1, "editions": {"docs": [ed]}})
        assert r.cover_url == _cover(1)
    [r] = await _ol({"title": "Dracula", "author_name": ["Bram Stoker"], "cover_i": 1})
    assert r.cover_url == _cover(1)


async def test_a_saved_foreign_cover_is_corrected_and_any_other_is_kept(db):
    from app.models.book import Book
    for saved, expected in ((_cover(1), _cover(2)), (_cover(77), _cover(77))):
        local = R("Threshing Day", "Rebecca Yarros", cover=saved, source="local")
        [found] = await _ol(THRESHING)
        assert _merge_and_rank([local, found], "threshing day")[0].cover_url == expected

        book = Book(title="Threshing Day", author="Rebecca Yarros", cover_url=saved, source="openlibrary",
                    title_normalized="threshing day", author_normalized="rebecca yarros")
        db.add(book)
        await db.flush()
        [found] = await _ol(THRESHING)
        await bs._store_in_catalog(db, [found])
        assert book.cover_url == expected
        await db.delete(book)
        await db.flush()

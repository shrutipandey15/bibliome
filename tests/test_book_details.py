"""The book page's blurb, opening and preview. No network: the pure text rules
run on small samples shaped like the real sources, the routes on a stub."""

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.models.book import Book
from app.services import book_details as bd
from tests.test_book_aggregates import _auth


def B(title="Frankenstein", author="Mary Shelley", **kw):
    return Book(title=title, author=author, **kw)


# ── Matching: the wrong blurb is worse than none ──

def test_same_book_needs_the_author_and_allows_a_subtitle():
    assert bd.same_book(B(), "Frankenstein; or, The Modern Prometheus", "Mary Shelley")
    assert not bd.same_book(B("Powerless", "Lauren Roberts"), "Powerless", "Elsie Silver")
    assert not bd.same_book(B("Powerless", None), "Powerless", "Elsie Silver")
    assert not bd.same_book(B("1984", "George Orwell"), "1984 Study Guide", "George Orwell")


# ── Cleaning ──

def test_blurb_loses_footnotes_and_edition_lists_but_keeps_paragraphs():
    raw = {"value": "A *fine* book by [Ann](https://x.y).\r\n\r\nSecond part.<br>Third.\n\n"
                    "([source][1])\n\n[1]: https://example.org\n\n----------\nAlso contained in:\n- Box"}
    assert bd.clean_blurb(raw) == "A fine book by Ann.\n\nSecond part.\n\nThird."
    assert bd.clean_blurb("  ") is None and bd.clean_blurb(None) is None


def test_first_line_skips_translations_and_introductions():
    polish = "Śnieg w gó\u00adrach top\u00adniał, a Bun\u00adny nie żył już od kil\u00adku ty\u00adgo\u00addni i był sam."
    intro = "In the introduction to the 1831 edition of Frankenstein, Mary Shelley presents herself as the daughter of two."
    assert bd.pick_first_line([polish, intro], "Mary Shelley") is None
    assert bd.pick_first_line([polish, "The snow in the mountains was melting."], "Donna Tartt") \
        == "The snow in the mountains was melting."


# ── The opening ──

PROSE = "It was a bright cold day in April, and the clocks were striking. " * 25


def book_text(middle):
    return f"Title: X\nLicence words.\n*** START OF THE PROJECT GUTENBERG EBOOK X ***\n{middle}\n*** END OF THE PROJECT GUTENBERG EBOOK X ***\nMore licence."


def test_opening_skips_contents_and_preface():
    text = book_text("PREFACE.\n\nThis preface explains the novel at some length.\n\n"
                     "CHAPTER I. Arrival\n\nCHAPTER II. Leaving\n\n"
                     f"CHAPTER I.\n\nARRIVAL\n\n{PROSE}\n\nCHAPTER II.\n\nSecond.")
    opening = bd.extract_opening(text)
    assert opening.startswith("It was a bright cold day")
    assert "preface" not in opening and "Second." not in opening and "licence" not in opening.lower()
    assert len(opening) <= bd.OPENING_MAX


def test_opening_keeps_a_short_first_line_and_ends_on_a_sentence():
    long = "One thing followed another in the usual way. " * 100
    opening = bd.extract_opening(book_text(f"Chapter 1\n\nMarley was dead.\n\n{long}"))
    assert opening.startswith("Marley was dead.\n\n")
    assert opening.endswith(".") and len(opening) <= bd.OPENING_MAX + 10


def test_no_chapter_one_means_no_opening():
    assert bd.extract_opening(book_text(PROSE)) is None
    assert bd.extract_opening("CHAPTER I\n\n" + PROSE) is None


def test_rights_follow_the_authors_death():
    assert bd.rights_are_clear(1940, 1925, 2026)          # Fitzgerald
    assert not bd.rights_are_clear(1976, 1920, 2026)      # Christie: free in the US only
    assert bd.rights_are_clear(None, 1813, 2026)
    assert not bd.rights_are_clear(None, 1920, 2026)
    assert not bd.rights_are_clear(None, None, 2026)


def test_a_failed_source_is_retried_sooner():
    now = datetime.now(timezone.utc)
    day_old = now - timedelta(days=1)
    assert bd.is_fresh(B(details={"complete": True}, details_at=day_old), now)
    assert not bd.is_fresh(B(details={"complete": False}, details_at=day_old), now)
    assert not bd.is_fresh(B(), now)


def test_preview_asks_english_editions_and_takes_the_most_generous():
    polish = B(isbn_13="9788328097308")
    assert bd.preview_isbns(polish, ["9788328097308", "9781984822178", "0140449132"]) == ["9781984822178"]
    assert bd.preview_isbns(polish, []) == ["9788328097308"]
    url = "https://books.google.com/books?id=%s\\u0026source=gbs_ViewAPI"
    text = ('var _GBSBookInfo = {"a":{"preview":"noview","preview_url":"' + url % "AAA" + '"},'
            '"b":{"preview":"partial","preview_url":"' + url % "BBB" + '"},'
            '"c":{"preview":"full","preview_url":"' + url % "CCC" + '"}};')
    assert bd.pick_preview(text) == {
        "preview_kind": "full", "preview_url": "https://books.google.com/books?id=CCC&printsec=frontcover"}
    assert bd.pick_preview("var _GBSBookInfo = {};") == {}


# The real one, before conftest stubs it out for every test.
_real_fetch = bd.fetch_details


async def test_one_source_failing_costs_only_its_own_section(monkeypatch):
    async def doc(client, book):
        return {"key": "/works/OL1W", "first_sentence": ["The snow in the mountains was melting."]}

    async def down(*a):
        raise TimeoutError

    async def preview(*a):
        return {"preview_kind": "partial", "preview_url": "https://books.google.com/books?id=x"}

    monkeypatch.setattr(bd, "_open_library_doc", doc)
    monkeypatch.setattr(bd, "_open_library_blurb", down)
    monkeypatch.setattr(bd, "_google_preview", preview)
    monkeypatch.setattr(bd, "_google_blurb", down)
    d = await _real_fetch(B())
    assert d["first_line"] and d["preview_kind"] == "partial" and "blurb" not in d
    assert d["complete"] is False


# ── The routes ──

async def _open(client, headers, **kw):
    r = await client.post("/api/books/resolve", headers=headers,
                          json={"title": "Piranesi", "author": "Susanna Clarke", **kw})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def test_a_search_result_gets_one_page_fetched_once(client, monkeypatch):
    calls = []

    async def found(book):
        calls.append(book.title)
        return {"blurb": "A house of statues.", "blurb_source": "openlibrary",
                "blurb_url": "https://openlibrary.org/works/OL1W", "complete": True}

    monkeypatch.setattr(bd, "fetch_details", found)
    h = await _auth(client, "about@example.com", "aboutreader")
    book_id = await _open(client, h)
    assert await _open(client, h, title="piranesi") == book_id
    for _ in range(2):
        r = await client.get(f"/api/books/{book_id}/about", headers=h)
        assert r.status_code == 200, r.text
        assert r.json()["blurb"] == "A house of statues."
    assert calls == ["Piranesi"]


async def test_a_source_going_down_keeps_what_was_there(client, db, monkeypatch):
    h = await _auth(client, "about2@example.com", "aboutreader2")
    book_id = await _open(client, h)
    book = await db.get(Book, uuid.UUID(book_id))
    book.details = {"blurb": "Kept.", "blurb_source": "google", "complete": True}
    book.details_at = datetime.now(timezone.utc) - timedelta(days=90)
    await db.commit()

    async def down(book):
        return {"complete": False}

    monkeypatch.setattr(bd, "fetch_details", down)
    body = (await client.get(f"/api/books/{book_id}/about", headers=h)).json()
    assert body["blurb"] == "Kept." and body["complete"] is False


async def test_about_needs_a_reader_and_a_real_book(client):
    assert (await client.get(f"/api/books/{uuid.uuid4()}/about")).status_code in (401, 403)
    h = await _auth(client, "about3@example.com", "aboutreader3")
    assert (await client.get(f"/api/books/{uuid.uuid4()}/about", headers=h)).status_code == 404
    bad = await client.post("/api/books/resolve", headers=h,
                            json={"title": "X", "cover_url": "http://169.254.169.254/"})
    assert bad.status_code == 422


DUTCH = ("'Threshing Day' is het nieuwe boek in de Fourth Wing-serie van bestsellerauteur Rebecca Yarros en "
         "bevat dertien verhalen over iedereens favoriete personages en hun draken. Welkom bij de Verkoring: de "
         "meedogenloze beproeving waar de eerstejaars zich binden met een draak of sterven tijdens hun poging.")
ENGLISH = "Thirteen cadets face the dragons who will choose them, or end them, on the day that changes everything."


@pytest.mark.parametrize("text,yes", [
    (ENGLISH, True), (DUTCH, False), (None, True), ("A count. A castle.", True), ("Мастер и Маргарита", False),
    ("Una novela sobre la memoria y el olvido, contada por una mujer que vuelve a su pueblo a enterrar a su madre.", False),
    ("Ein Roman über eine Frau, die in ihr Dorf zurückkehrt, und was in der Nacht am Fluss wirklich geschah.", False),
    ("Um romance sobre a memória e as mulheres que voltam a casa, a cada verão, para enterrar os seus mortos.", False),
])
def test_only_english_blurbs(text, yes):
    assert bd.is_english(text) is yes


async def test_a_longer_blurb_in_another_language_does_not_win(monkeypatch):
    monkeypatch.setattr(bd.get_settings(), "GOOGLE_BOOKS_API_KEY", "k", raising=False)
    book = Book(title="Threshing Day", author="Rebecca Yarros")
    item = lambda i, text: {"id": i, "volumeInfo": {"title": book.title, "authors": [book.author], "description": text}}
    transport = httpx.MockTransport(lambda req: httpx.Response(200, json={"items": [item("nl", DUTCH), item("en", ENGLISH)]}))
    async with httpx.AsyncClient(transport=transport) as c:
        assert (await bd._google_blurb(c, book))["blurb"] == ENGLISH


def test_a_saved_foreign_blurb_is_fetched_again():
    now = datetime.now(timezone.utc)
    assert bd.is_fresh(Book(details={"blurb": ENGLISH, "complete": True}, details_at=now))
    assert not bd.is_fresh(Book(details={"blurb": DUTCH, "complete": True}, details_at=now))


def test_a_terse_english_blurb_is_still_english():
    assert bd.is_english("What we know about dark matter and what we have yet to discover "
                         "Astronomical observations have confirmed dark matter exists")

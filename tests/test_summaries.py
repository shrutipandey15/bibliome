"""Our own summaries: onto the right book, shown as ours, and offered to search."""

from pathlib import Path

import pytest

from app.routers import book_pages, og
from app.routers import books as routes
from app.services import listed_books
from scripts.import_summaries import MIN_WORDS, parse, run
from tests.test_og_head import SHELL
from tests.test_public_books import _book


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    for lim in (routes.public_read_limiter, book_pages.page_limiter):
        lim._hits.clear()
    monkeypatch.setattr(listed_books, "_cache", None)
    monkeypatch.setattr(listed_books, "TTL", 0)
    monkeypatch.setattr(og, "_index_html", lambda name="index.html": SHELL)


WORDS = "It is slow and strange and kind. " * 8


async def test_a_summary_goes_on_the_plain_edition_and_lists_it(client, db):
    fancy = await _book(db, "Piranesi (Deluxe Edition)", "Susanna Clarke", popularity=9)
    book = await _book(db, "Piranesi", "Clarke, Susanna")
    await _book(db, "Piranesi", "Someone Else")
    file = f"note\n\n## Piranesi | Susanna Clarke\n{WORDS}\n"
    assert await run(db, file)
    await db.commit()
    page = (await client.get(f"/books/{book.id}")).text
    assert "It is slow and strange" in page and "Written for Bibliome" in page and 'content="index, follow"' in page
    assert 'content="noindex, follow"' in (await client.get(f"/books/{fancy.id}")).text
    sitemap = (await client.get("/sitemap-books.xml")).text
    assert str(book.id) in sitemap and sitemap.count("<loc>") == 1
    # Nothing under the heading takes it off again.
    assert await run(db, "## Piranesi | Susanna Clarke\n")
    await db.commit()
    assert "<loc>" not in (await client.get("/sitemap-books.xml")).text


async def test_what_cannot_be_placed_is_said_and_skipped(db, capsys):
    book = await _book(db, "Circe", "Madeline Miller")
    typed = await _book(db, "My Novel", "Me", source="user")
    assert not await run(db, f"## Circe | Madeline Miller\ntoo short\n\n## My Novel | Me\n{WORDS}")
    out = capsys.readouterr().out
    assert "SKIPPED" in out and "NOT FOUND" in out
    await db.refresh(book), await db.refresh(typed)
    assert book.summary is None and typed.summary is None
    with pytest.raises(ValueError):
        parse("## No author here\nwords")


def test_the_drafts_we_ship_are_all_usable():
    books = parse((Path(__file__).parent.parent / "content/summaries.md").read_text())
    assert len(books) == 10 and all(len(s.split()) >= MIN_WORDS for *_, s in books)

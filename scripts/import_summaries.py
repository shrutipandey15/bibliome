"""
Put our own book summaries on their pages, from a text file:

    ## Dracula | Bram Stoker
    The summary. Blank lines make paragraphs.

    ## The Secret History | Donna Tartt
    ...

A book with a summary shows it instead of the fetched blurb, and its page is
offered to search engines. Running it again replaces what changed; `## Title |
Author` with nothing under it takes the summary off. Books are matched to the
catalog, never created: one that isn't there is reported (search for it once on
the site, then run this again).

Read-only by default. Pass --commit to write.

    python -m scripts.import_summaries content/summaries.md
    python -m scripts.import_summaries content/summaries.md --commit
"""

import argparse
import asyncio
import re
import sys
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.book import Book
from app.models.book_entry import BookEntry
from app.services.book_search import normalize
from app.services.listed_books import same_book
from app.services.public_books import known_outside

MIN_WORDS = 40      # shorter than this isn't worth a search engine's visit


def parse(text: str) -> list[tuple[str, str, str]]:
    """[(title, author, summary)]. Anything before the first ## is a note to self."""
    out = []
    for block in re.split(r"^## +", text, flags=re.M)[1:]:
        head, _, body = block.partition("\n")
        title, bar, author = (p.strip() for p in head.partition("|"))
        if not (title and bar and author):
            raise ValueError(f'"## {head}" should be "## Title | Author"')
        out.append((title, author, body.strip()))
    return out


async def find(db: AsyncSession, title: str, author: str) -> Book | None:
    """The catalog row whose page to use: the plain title, then the one most readers have."""
    readers = select(func.count(BookEntry.id)).where(BookEntry.book_id == Book.id).scalar_subquery()
    rows = (await db.execute(
        select(Book).where(Book.title_normalized.startswith(normalize(title), autoescape=True))
        .order_by(readers.desc(), Book.popularity.desc(), Book.id))).scalars().all()
    hits = [b for b in rows if same_book(b.title, b.author) == same_book(title, author) and known_outside(b)]
    return min(hits, key=lambda b: (not b.summary, normalize(b.title) != normalize(title)), default=None)


async def run(db: AsyncSession, text: str) -> bool:
    """Set them all on `db`, saying what happened to each. True if every one was placed."""
    ok = True
    for title, author, summary in parse(text):
        words = len(summary.split())
        book = await find(db, title, author)
        if summary and words < MIN_WORDS:
            ok, said = False, f"SKIPPED, only {words} words (needs {MIN_WORDS})"
        elif book is None:
            ok, said = False, "NOT FOUND in the catalog"
        elif (book.summary or "") == summary:
            said = "no change"
        else:
            said = "removed" if not summary else "replaced" if book.summary else "added"
            book.summary = summary or None
        print(f"{title} — {author}: {said}" + (f"  /books/{book.id}" if book else ""))
    await db.flush()
    return ok


async def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("file", type=Path)
    ap.add_argument("--commit", action="store_true")
    args = ap.parse_args()
    from app.database import async_session, engine
    engine.echo = False
    async with async_session() as db:
        ok = await run(db, args.file.read_text(encoding="utf-8"))
        if args.commit:
            await db.commit()
            print("\nSaved. The book sitemap picks them up within 10 minutes.")
        else:
            await db.rollback()
            print("\nNothing saved. Add --commit to save.")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))

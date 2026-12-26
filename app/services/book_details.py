"""What the book page shows about a book nobody has to own yet: the full blurb,
and something real to read from it.

Search keeps a 200-character taste of a description. This fetches the whole
thing the first time a reader opens the book, and stores it on the catalog row.

  blurb       Google Books (needs GOOGLE_BOOKS_API_KEY), else Open Library
  opening     the first page or so of a public-domain text, read in the app
  first_line  the book's first sentence, as Open Library records it
  preview     a link to Google's own preview, only when it says there is one

Everything here is best effort. A source that fails costs its section, never the
page, and marks the result incomplete so it is tried again sooner.
"""

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.book import Book
from app.services.book_search import BookResult, _is_same_book, _is_study_aid, normalize, outside_headers

logger = logging.getLogger("bibliome.details")

FRESH = timedelta(days=60)
RETRY = timedelta(minutes=10)       # when a source failed
# Open Library has slow spells (9s+ for a search). The two stages together stay
# under nginx's 30s proxy_read_timeout.
TIMEOUT = 9.0
SEARCH_CAP, SOURCE_CAP = 15, 12
OPENING_MIN, OPENING_MAX = 1200, 2200
OPENING_BYTES = 160_000             # enough to get past a preface to chapter one


def is_fresh(book: Book, now: datetime | None = None) -> bool:
    if not book.details_at or book.details is None:
        return False
    if not is_english(book.details.get("blurb")):
        return False                # stored before blurbs were checked
    age = (now or datetime.now(timezone.utc)) - book.details_at
    return age < (FRESH if book.details.get("complete") else RETRY)


# ── Pure text handling ──

def same_book(book: Book, title: str, author: str | None) -> bool:
    """Is this outside record our book? Title alone is never enough: "Powerless"
    is three different books, and the wrong blurb is worse than none."""
    if not title or not author or not book.author:
        return False
    theirs = BookResult(title=title, author=author, cover_url=None, isbn=None,
                        published_year=None, description=None)
    if _is_study_aid(theirs):
        return False
    ours = BookResult(title=book.title, author=book.author, cover_url=None, isbn=None,
                      published_year=None, description=None)
    if _is_same_book(ours, theirs):
        return True
    # "Frankenstein; or, The Modern Prometheus" is Frankenstein.
    ours.title, theirs.title = (re.split(r"[:;]", t)[0].strip() for t in (book.title, title))
    return normalize(ours.title) == normalize(theirs.title) and _is_same_book(ours, theirs)


def clean_blurb(raw) -> str | None:
    """Plain paragraphs. Open Library's are hand-written markdown, often with a
    source footnote or a list of other editions hanging off the end."""
    if isinstance(raw, dict):
        raw = raw.get("value")
    if not isinstance(raw, str):
        return None
    s = raw.replace("\r\n", "\n")
    s = re.split(r"\n\s*-{4,}\s*(?:\n|$)", s)[0]                 # "-----" then editions
    s = re.sub(r"(?m)^\s*\[[^\]]+\]:\s*\S+.*$", "", s)           # [1]: https://…
    s = re.sub(r"\(\s*\[?source\]?[^)\n]*\)+", "", s, flags=re.I)  # ([source][1])
    s = re.sub(r"\[([^\]]+)\](?:\([^)]*\)|\[[^\]]*\])", r"\1", s)  # links → their words
    s = re.sub(r"<br\s*/?>|</p>", "\n\n", s, flags=re.I)
    s = re.sub(r"</?[a-zA-Z][^>]*>", "", s)
    s = re.sub(r"\*{1,3}|(?<!\w)_|_(?!\w)", "", s)
    s = re.sub(r"[ \t]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s).strip()
    return s or None


# Common in English and rare elsewhere: not "is", "in" or "was" (Dutch, German),
# nor "a" or "as" (Portuguese, Hungarian).
_ONLY_ENGLISH = {"the", "and", "of", "to", "with", "his", "her", "that", "for", "from", "by", "who",
                 "this", "their", "they", "she", "he", "it", "an", "on", "but", "you", "when", "are",
                 "have", "has", "not", "what", "about", "which", "will", "been", "into", "your"}


def is_english(text: str | None) -> bool:
    """Judged by the words: sources label language badly or not at all. English
    prose runs at 20% or more of these, a Dutch blurb under 5% even while naming
    English titles. A line too short to tell is given the benefit of the doubt."""
    words = re.findall(r"[^\W\d_]+", (text or "").lower())
    if len(words) < 12:
        return not text or not words or sum(map(len, re.findall(r"[a-z]+", text.lower()))) > len("".join(words)) / 2
    return sum(w in _ONLY_ENGLISH for w in words) / len(words) >= 0.1


_FIRST_HEADING = re.compile(
    r"^\W*(?:(?:chapter|letter|stave|book|part)\s+(?:1|i|one|the first)\b|i\.?\W*$)", re.I)
_ANY_HEADING = re.compile(
    r"^\W*(?:(?:chapter|letter|stave|book|part|volume)\s+(?:\d+|[ivxlc]+|one|two|the \w+)\b|[ivxlc]+\.?\W*$)", re.I)


def extract_opening(text: str) -> str | None:
    """The first page or so of the story itself, out of a plain-text ebook.

    Finds the first "Chapter 1" that is followed by prose rather than by another
    heading (that one is the table of contents). A book with no such heading
    returns None: guessing would serve a preface as the novel's opening.
    """
    start = re.search(r"\*\*\* ?START OF TH.*?\*\*\*", text, re.S)
    if not start:
        return None
    body = re.split(r"\*\*\* ?END OF TH", text[start.end():])[0].replace("\r\n", "\n")
    paras = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", body)]
    paras = [p for p in paras if p]

    for i, p in enumerate(paras):
        if not _FIRST_HEADING.match(p) or len(p) > 120:
            continue
        j = i + 1
        # Past the chapter's own title, a dateline, an illustration note.
        while j < len(paras) and j <= i + 6 and not _is_prose(paras[j]):
            if _ANY_HEADING.match(paras[j]) and not _FIRST_HEADING.match(paras[j]):
                break
            j += 1
        if j < len(paras) and _is_prose(paras[j]):
            return _take(paras[j:])
    return None


def _is_prose(p: str) -> bool:
    if p.startswith("[") or p.startswith("(") or p.startswith("_("):
        return False
    if _ANY_HEADING.match(p) and len(p) < 120:
        return False
    return p != p.upper() and p.rstrip("_”\"’'").endswith((".", "?", "!", "—", ":", ";", ","))


def _take(paras: list[str]) -> str | None:
    out, size = [], 0
    for p in paras:
        if size and _ANY_HEADING.match(p) and len(p) < 120:
            break                                   # a very short first chapter
        if p.startswith("[Illustration") or re.fullmatch(r"[\W_]+", p):
            continue
        p = re.sub(r"\[Illustration[^\]]*\]|\{\d+\}|\[\d+\]", "", p)
        p = re.sub(r"(?<!\w)_|_(?!\w)", "", p).replace("--", "—").strip()
        if size + len(p) > OPENING_MAX:
            if size < OPENING_MIN:
                cut = p[:OPENING_MAX - size]
                end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind("; "))
                if end > 0:
                    out.append(cut[:end + 1])
            break
        out.append(p)
        size += len(p)
        if size >= OPENING_MIN:
            break
    return "\n\n".join(out) or None


# No "a" or "i": they are words in Polish, Spanish and Italian too.
_ENGLISH = {"the", "an", "of", "and", "to", "was", "is", "it", "had", "that", "when", "my",
            "he", "she", "they", "we", "at", "for", "with", "his", "her", "me", "in", "on"}


def pick_first_line(lines, author: str = "") -> str | None:
    """Open Library mixes in every translation's first sentence ("Śnieg w górach
    topniał…"), and some editors' introductions, which give themselves away by
    naming the author. Keep the first that is neither, and is a line, not a page."""
    surname = normalize(author).split()[-1:] if author else []
    for raw in lines or []:
        line = clean_blurb(raw)
        if not line:
            continue
        line = line.replace("\u00ad", "")            # soft hyphens
        words = set(re.findall(r"\w+", line.lower()))
        if 15 <= len(line) <= 300 and len(_ENGLISH & words) >= 2 and not words & set(surname):
            return line
    return None


def rights_are_clear(death_year: int | None, first_published: int | None, this_year: int) -> bool:
    """Free in the US is not free everywhere: much of the world counts 70 years
    from the author's death. Unknown death date → only the clearly old."""
    if death_year:
        return death_year + 70 < this_year
    return bool(first_published and first_published < 1870)


# ── The sources ──

async def _json(client: httpx.AsyncClient, url: str, **params):
    try:
        r = await client.get(url, params=params or None)
    except httpx.TransportError:        # Open Library stalls now and then; ask once more
        r = await client.get(url, params=params or None)
    r.raise_for_status()
    return r.json()


async def _google_blurb(client, book: Book) -> dict:
    key = get_settings().GOOGLE_BOOKS_API_KEY
    if not key:
        return {}           # the anonymous quota is shared worldwide, and spent
    data = await _json(client, "https://www.googleapis.com/books/v1/volumes",
                       q=f'intitle:"{book.title}" inauthor:"{book.author}"', maxResults=20, langRestrict="en", key=key)
    best = {}
    for item in data.get("items", []):
        info = item.get("volumeInfo", {})
        if not same_book(book, info.get("title", ""), (info.get("authors") or [None])[0]):
            continue
        text = clean_blurb(info.get("description"))
        if text and is_english(text) and len(text) > len(best.get("blurb", "")):
            best = {"blurb": text, "blurb_source": "google",
                    "blurb_url": f"https://books.google.com/books?id={item['id']}"}
    return best


def preview_isbns(book: Book, isbns: list[str]) -> list[str]:
    """English-language editions first (978-0, 978-1): the catalog's own ISBN is
    whichever edition search met first, which may be the Polish one."""
    english = [i for i in isbns if re.match(r"978[01]", i) and len(i) == 13]
    return english[:30] or [i for i in (book.isbn_13 or book.isbn_10,) if i]


async def _google_preview(client, book: Book, doc: dict) -> dict:
    """Google's documented no-key lookup. Its answer is for the server's country."""
    isbns = preview_isbns(book, doc.get("isbn") or [])
    if not isbns:
        return {}
    r = await client.get("https://books.google.com/books", params={
        "bibkeys": ",".join(f"ISBN:{i}" for i in isbns), "jscmd": "viewapi"})
    r.raise_for_status()
    return pick_preview(r.text)


def pick_preview(text: str) -> dict:
    """The most generous edition in `var _GBSBookInfo = {…};`, if any shows pages."""
    found = json.loads(text[text.index("{"):text.rindex("}") + 1])
    for kind in ("full", "partial"):
        for info in found.values():
            vol = re.search(r"[?&]id=([\w-]+)", info.get("preview_url") or "")
            if info.get("preview") == kind and vol:
                return {"preview_kind": kind,
                        "preview_url": f"https://books.google.com/books?id={vol[1]}&printsec=frontcover"}
    return {}


async def _open_library_doc(client, book: Book) -> dict:
    data = await _json(
        client, "https://openlibrary.org/search.json",
        title=re.split(r"[:;]", book.title)[0], author=book.author, limit=5,
        fields="key,title,author_name,author_key,first_sentence,first_publish_year,id_project_gutenberg,isbn")
    return next((d for d in data.get("docs", [])
                 if same_book(book, d.get("title", ""), (d.get("author_name") or [None])[0])), {})


async def _open_library_blurb(client, doc: dict) -> dict:
    if not doc:
        return {}
    work = await _json(client, f"https://openlibrary.org{doc['key']}.json")
    text = clean_blurb(work.get("description"))
    return {"blurb": text, "blurb_source": "openlibrary",
            "blurb_url": f"https://openlibrary.org{doc['key']}"} if text and is_english(text) else {}


async def _opening(client, doc: dict, book: Book) -> dict:
    ids = [i for i in doc.get("id_project_gutenberg") or [] if str(i).isdigit()][:3]
    if not ids or not doc.get("author_key"):
        return {}
    author = await _json(client, f"https://openlibrary.org/authors/{doc['author_key'][0]}.json")
    died = re.search(r"\b(\d{4})\b", author.get("death_date") or "")
    if not rights_are_clear(int(died[1]) if died else None, doc.get("first_publish_year"),
                            datetime.now(timezone.utc).year):
        return {}
    for gid in ids:                 # some of these are translations
        text = await _head_of(client, f"https://www.gutenberg.org/cache/epub/{gid}/pg{gid}.txt")
        header = text[:3000]
        title = re.search(r"(?m)^Title:\s*(.+)$", header)
        if not re.search(r"(?m)^Language:\s*English", header) or not title \
                or not same_book(book, title[1].strip(), book.author):
            continue
        opening = extract_opening(text)
        if opening:
            return {"opening": opening}
    return {}


async def _head_of(client, url: str) -> str:
    """The start of a text file, stopping the download once there's enough."""
    buf = b""
    async with client.stream("GET", url) as r:
        r.raise_for_status()
        async for chunk in r.aiter_bytes():
            buf += chunk
            if len(buf) >= OPENING_BYTES:
                break
    return buf.decode("utf-8", "ignore").lstrip("\ufeff")


async def fetch_details(book: Book) -> dict:
    """Everything the outside world has on this book. Never raises."""
    if not book.author:
        return {"complete": True}   # nothing can be matched safely (see same_book)
    out, complete = {}, True
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True,
                                 headers=outside_headers()) as client:
        try:
            doc = await asyncio.wait_for(_open_library_doc(client, book), timeout=SEARCH_CAP)
        except Exception as e:
            logger.info("Details for %r: Open Library search failed: %r", book.title, e)
            doc, complete = {}, False
        # Separate, so one source failing costs only its own section. Google's
        # blurb last: the publisher's wins over the hand-written one.
        results = await asyncio.gather(*(asyncio.wait_for(job, timeout=SOURCE_CAP) for job in (
            _open_library_blurb(client, doc),
            _opening(client, doc, book),
            _google_preview(client, book, doc),
            _google_blurb(client, book),
        )), return_exceptions=True)
    line = pick_first_line(doc.get("first_sentence"), book.author)
    if line:
        out["first_line"] = line
    for r in results:
        if isinstance(r, BaseException):
            logger.info("Details for %r: a source failed: %r", book.title, r)
            complete = False
        else:
            out.update(r)
    out["complete"] = complete
    return out


async def refresh(db: AsyncSession, book: Book) -> None:
    """Fetch and store. Commits first to hand the connection back: the pool is
    small and this waits on other people's servers. (expire_on_commit is off, so
    ``book`` stays readable.)"""
    await db.commit()
    found = await fetch_details(book)
    if not found["complete"]:
        # A source being down must not blank what an earlier visit found.
        kept = dict(book.details or {})
        if not is_english(kept.get("blurb")):
            for k in ("blurb", "blurb_source", "blurb_url"):
                kept.pop(k, None)
        found = {**kept, **found}
    book.details, book.details_at = found, datetime.now(timezone.utc)

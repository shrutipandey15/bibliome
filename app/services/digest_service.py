"""The weekly digest: one letter a week about the reader, delivered in the app.

Two layers:
  - ``build_digest``: pure. Shelf + DNA + past digests in, a dict of sections out.
    No database, no clock of its own, so every rule is testable in isolation.
  - ``run_due_digests``: who is due (their day and hour, in their timezone),
    claim the week, notify (in-app + push).

The notification carries the subject and the lead's tease: the one thing held
back. The digest page (/digest/<period>) shows everything.

In-app, not email, on purpose: the free email plan is kept for password resets
and other mail that matters.

All text lives in ``digest_copy``. Feelings and archetypes come from
``app.utils.emotions`` and ``dna_engine``, never from a list kept here.
"""

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.book_entry import BookEntry
from app.models.notification import NotificationDigest, NotificationPrefs, TIER_DIGEST
from app.models.user import User
from app.services import digest_copy as copy
from app.services.dna_engine import DISCERNING_READER, PERSONALITY_TYPES
from app.utils.emotions import EMOTIONS, EMOTIONS_BY_SLUG, canonicalize

logger = logging.getLogger("bibliome.digest")

ARCHETYPES = [*PERSONALITY_TYPES, DISCERNING_READER]
EMOTION_SLUGS = [e["slug"] for e in EMOTIONS]
LATE_LIMIT = timedelta(hours=36)
# Near-anniversaries for "a line from your past self", in days, ± the slack.
ANNIVERSARIES = (30, 91, 182, 365)
ANNIVERSARY_SLACK = 7


# ── Inputs ────────────────────────────────────────────────────────────────────

@dataclass
class Book:
    id: str
    title: str
    status: str
    created_at: datetime
    author: str | None = None
    finished_at: date | None = None
    note: str | None = None          # notes, else the finish thought
    emotions: dict[str, int] = field(default_factory=dict)   # slug -> strength
    # What the week's own section needs: when it was started, set down, felt.
    cover_url: str | None = None
    started_at: date | None = None
    set_down_at: date | None = None
    intensity: int | None = None
    felt_at: date | None = None      # when a feeling was last added (UTC day); None if unknown

    @property
    def opened(self) -> bool:
        return self.status != "want_to_read"

    @property
    def day(self) -> date:
        return self.finished_at or self.created_at.date()


def book_from_entry(e: BookEntry) -> Book:
    emotions: dict[str, int] = {}
    for em in e.emotions:
        slug = canonicalize(em.emotion_id)
        if slug:
            emotions[slug] = max(emotions.get(slug, 0), em.strength or 5)
    note = (e.notes or "").strip() or (e.finish_thought or "").strip() or None
    felt = [em.created_at for em in e.emotions if getattr(em, "created_at", None)]
    # The read that counts is the newest; its set-down date isn't on the entry.
    reads = e.__dict__.get("reads") or []
    set_down = reads[-1].set_down_at if reads else None
    return Book(id=str(e.id), title=e.title, status=e.status, created_at=e.created_at,
                finished_at=e.finished_at, note=note, emotions=emotions, author=e.author,
                cover_url=e.cover_url, started_at=e.started_at, set_down_at=set_down,
                intensity=e.intensity, felt_at=max(felt).date() if felt else None)


# ── Small helpers ─────────────────────────────────────────────────────────────

class _Fields(dict):
    """str.format_map that leaves an unknown field visible instead of raising."""
    def __missing__(self, key):
        return "{" + key + "}"


def _fill(text: str, **fields) -> str:
    return text.format_map(_Fields(fields))


def _ename(slug: str) -> str:
    return EMOTIONS_BY_SLUG[slug]["name"]


def _num(n: int) -> str:
    return copy.NUMBER_WORDS[n] if 0 <= n < len(copy.NUMBER_WORDS) else str(n)


def _ago(days: int) -> str:
    """'six weeks', 'three months', 'a year' — never a raw day count."""
    if days < 60:
        weeks = max(1, round(days / 7))
        return "a week" if weeks == 1 else f"{_num(weeks)} weeks"
    if days < 330:
        months = round(days / 30.4)
        return f"{_num(months)} months"
    years = max(1, round(days / 365))
    return "a year" if years == 1 else f"{_num(years)} years"


def _pick(seed: str, items: list):
    """A stable choice per (reader, week), so a re-render shows the same thing."""
    return items[int(hashlib.sha256(seed.encode()).hexdigest(), 16) % len(items)]


def question_for(period: str) -> dict:
    """The week's question, the same for every reader; walks the list in order."""
    y, w = (int(x) for x in period.split("-"))
    weeks = (date.fromisocalendar(y, w, 1) - date(2024, 1, 1)).days // 7
    return copy.QUESTIONS[weeks % len(copy.QUESTIONS)]


def previous_period(period: str) -> str:
    y, w = (int(x) for x in period.split("-"))
    return period_of(datetime.combine(date.fromisocalendar(y, w, 1) - timedelta(days=7), datetime.min.time()))


def emotion_of_week(week_monday: date) -> str:
    """Same for every reader in a week; walks the whole list before repeating."""
    weeks = (week_monday - date(2024, 1, 1)).days // 7
    return EMOTION_SLUGS[weeks % len(EMOTION_SLUGS)]


def _section(kind: str, body: str, link: str, tease: str | None = None, **data) -> dict:
    return {"kind": kind, "title": copy.TITLES[kind], "body": body,
            "tease": tease or body, "link": link, "data": data}


# ── The sections ──────────────────────────────────────────────────────────────
# Each returns a section dict, or None when it has nothing true to say.

def _letter(archetype_id, name, books, top_emotion, history, period):
    sent = {h.get("letter_id") for h in history}
    recent = next((b.title for b in sorted(books, key=lambda b: b.created_at, reverse=True) if b.opened), None)
    for letter in copy.ARCHETYPE_LETTERS.get(archetype_id, []):
        if letter["id"] in sent or ("{book}" in letter["text"] and not recent):
            continue
        text = _fill(letter["text"], name=name, book=recent or "", emotion=top_emotion)
        first = text.split("\n\n")[1] if text.count("\n\n") >= 2 else text
        tease = first.split(". ")[0].rstrip(".") + "."
        return _section("archetype_letter", text, f"/?view=dna&letter={period}", tease,
                        letter_id=letter["id"], archetype=archetype_id)
    return None


def _weather(books, today, archetype, period):
    def tally(bs):
        t: dict[str, int] = {}
        for b in bs:
            for slug, strength in b.emotions.items():
                t[slug] = t.get(slug, 0) + strength
        return t
    counts = tally([b for b in books if (today - b.day).days <= 30])
    if len(counts) < 3:
        counts = tally(books)
    if len(counts) < 3 and archetype and archetype.get("primary_emotions"):
        counts = {s: 3 - i for i, s in enumerate(archetype["primary_emotions"])}
    if len(counts) < 3:
        return None
    top = sorted(counts, key=lambda s: -counts[s])[:3]
    # The runner-up's share, to the nearest ten, kept off the extremes.
    p = min(90, max(20, round(10 * counts[top[1]] / sum(counts.values())) * 10))
    tmpl = _pick(period, copy.WEATHER)
    text = _fill(tmpl["text"], e1=_ename(top[0]), e2=_ename(top[1]), e3=_ename(top[2]), p=p)
    tease = text.split(". ")[0].rstrip(".") + "."
    return _section("weather", text, f"/digest/{period}#weather", tease,
                    emotions=top, emotion=top[0], p=p, forecast=text)


def _news_section(n):
    if n["type"] == "spike":
        body = _fill(copy.NEWS_SPIKE, book=n["book"], x=n["x"])
    elif n["type"] == "published":
        d = date.fromisoformat(n["date"])
        body = _fill(copy.NEWS_PUBLISHED, book=n["book"], n=n["years"], date=f"{d.day} {d:%B %Y}")
    else:
        tmpl = copy.NEWS_AUTHOR_TURNS if n["alive"] else copy.NEWS_AUTHOR_BORN
        body = _fill(tmpl, book=n["book"], author=n["author"], n=n["years"])
    data = {k: v for k, v in n.items() if k not in ("id",)}
    return _section("while_away", body, f"/?entry={n['entry_id']}", copy.WHILE_AWAY_TEASE,
                    **data, news_id=n["id"])


def _while_away(books, today, news=(), history=()):
    """Outside news about the shelf first (never the same item twice in a year),
    then the reader's own anniversary: a year since they finished a book."""
    seen = {h.get("news_id") for h in history[:52]}
    for n in news:
        if n["id"] not in seen:
            return _news_section(n)
    for b in sorted(books, key=lambda b: b.day):
        if not b.finished_at:
            continue
        years = today.year - b.finished_at.year
        if years < 1:
            continue
        try:
            anniv = b.finished_at.replace(year=today.year)
        except ValueError:            # 29 February
            anniv = b.finished_at.replace(year=today.year, day=28)
        if abs((today - anniv).days) <= 3:
            when = "A year" if years == 1 else f"{_num(years).capitalize()} years"
            body = _fill(copy.ANNIVERSARY, when=when, book=b.title)
            return _section("while_away", body, f"/?entry={b.id}", copy.WHILE_AWAY_TEASE,
                            entry_id=b.id, book=b.title, years=years)
    return None


def _emotion_week(books, slug, period):
    essay = copy.EMOTION_ESSAYS[slug]
    holders = [b for b in books if slug in b.emotions]
    if holders:
        b = max(holders, key=lambda b: (b.emotions[slug], b.created_at))
        body = essay + "\n" + _fill(copy.EMOTION_CLOSEST, book=b.title)
        return _section("emotion_of_week", body, f"/digest/{period}#emotion_of_week",
                        essay + "\n" + copy.EMOTION_CLOSEST_TEASE,
                        emotion=slug, entry_id=b.id, book=b.title)
    if not books:   # nothing on the shelf to ask about yet
        return _section("emotion_of_week", essay, f"/digest/{period}#emotion_of_week", emotion=slug)
    return _section("emotion_of_week", essay + "\n" + copy.EMOTION_ASK,
                    f"/digest/{period}#emotion_of_week", emotion=slug)


def _drift(v2):
    profiles = (v2 or {}).get("profiles") or {}
    current, enduring = profiles.get("current") or {}, profiles.get("enduring") or {}
    if not current:
        return None
    deltas = {s: current.get(s, 0) - enduring.get(s, 0) for s in current if s in EMOTIONS_BY_SLUG}
    slug, delta = max(deltas.items(), key=lambda kv: kv[1], default=(None, 0))
    if slug and delta >= 0.015:
        degree = copy.DRIFT_DEGREES[0 if delta < 0.04 else 1 if delta < 0.08 else 2]
        body = _fill(copy.DRIFT_MOVED, degree=degree, emotion=_ename(slug))
        s = _section("drift", body, "/?view=dna", copy.DRIFT_TEASE, emotion=slug, degree=degree)
        s["notable"] = degree != copy.DRIFT_DEGREES[0]
        return s
    near = (v2.get("leaning") or {}).get("id")
    t = next((a for a in ARCHETYPES if a["id"] == near), None)
    if not t or not t["primary_emotions"]:
        return None
    body = _fill(copy.DRIFT_STILL, emotion=_ename(t["primary_emotions"][0]), archetype=t["name"])
    s = _section("drift", body, "/?view=dna", emotion=t["primary_emotions"][0], toward=near)
    s["notable"] = False
    return s


def _waiting(books, v2, zero_streak):
    tagged = [b for b in books if b.opened and b.emotions]
    needed = max(1, (v2 or {}).get("needed", 5) - len(tagged))
    progress = _fill(copy.WAITING_PROGRESS, n=_num(needed).capitalize(), s="" if needed == 1 else "s")
    shown = [copy.WAITING_HEADLINE, progress]
    extra = []      # held back for the app
    if not books:   # one more clue for every week the shelf stays empty
        extra.append(copy.WAITING_CLUES[min(zero_streak, len(copy.WAITING_CLUES) - 1)])
        shown.append(copy.WAITING_CLUE_TEASE)
    tally: dict[str, int] = {}
    for b in tagged:
        for slug in b.emotions:
            tally[slug] = tally.get(slug, 0) + 1
    if tally:
        top = max(tally, key=tally.get)
        k = sum(1 for a in ARCHETYPES if top in a["primary_emotions"])
        if k:
            extra.append(_fill(copy.WAITING_HINT, emotion=_ename(top), k=_num(k), total=_num(len(ARCHETYPES))))
    return _section("dna_waiting", "\n".join([*shown[:2], *extra]), "/?add=1", "\n".join(shown))


def _shelf_news(opened, outside, today):
    if not outside:
        return []
    from app.services.shelf_news import find_news, infos_from_json
    return find_news([{"entry_id": b.id, "title": b.title, "author": b.author} for b in opened],
                     infos_from_json(outside.get("infos")),
                     {t: tuple(v) for t, v in (outside.get("views") or {}).items()}, today)


def _question(period, last_count):
    """This week's question, plus last week's answers once three or more readers
    shared theirs (the answers themselves are only ever shown in the app)."""
    q = question_for(period)
    ask = _fill(copy.QUESTION_ASK, q=q["text"])
    data = {"question_id": q["id"], "question": q["text"], "question_period": period}
    body = ask
    if last_count >= 3:
        last = question_for(previous_period(period))
        body += "\n" + _fill(copy.QUESTION_RESULTS, n=_num(last_count), q=last["text"])
        data |= {"results_period": previous_period(period), "results_question": last["text"]}
    return _section("weekly_question", body, f"/digest/{period}#weekly_question", ask, **data)


# ── This week (H) ─────────────────────────────────────────────────────────────
# What the reader actually did in the seven days the issue covers. Every
# sentence is a template from digest_copy (WEEK, HEADLINES, CHANGE, PAST_INTROS)
# filled with the reader's own data, in their chosen voice.

DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]
# Below this many books with a feeling, "your shelf usually runs on" isn't true yet.
USUAL_MIN_TAGGED = 5
# Two quiet issues in a row, then books again: "Welcome back".
QUIET_FOR_BACK = 2
# After this many quiet issues in a row, only every other week is sent.
QUIET_SKIP_FROM = 6
# A note has to be at least this old to come from "your past self".
PAST_MIN_DAYS = 21
MAX_WEEK_LINES = 5


@dataclass
class WeekBook:
    book: Book
    state: str            # finished | set_down | started


def _top(book: Book) -> tuple[str, int] | None:
    return max(book.emotions.items(), key=lambda kv: (kv[1], kv[0])) if book.emotions else None


def _when(d: date, today: date) -> str:
    """'March', or 'March 2025' when it isn't this year."""
    return MONTHS[d.month - 1] if d.year == today.year else f"{MONTHS[d.month - 1]} {d.year}"


def _titles(titles: list[str]) -> str:
    return titles[0] if len(titles) == 1 else ", ".join(titles[:-1]) + " and " + titles[-1]


def week_books(books: list[Book], start: date, end: date) -> list[WeekBook]:
    """Finished, set down or started inside [start, end). A book finished this
    week isn't also "started". Backfilled books (read earlier, logged now) have
    dates outside the week, so they aren't this week's."""
    inside = lambda d: d is not None and start <= d < end   # noqa: E731
    out = []
    for b in books:
        if b.status == "finished" and inside(b.finished_at):
            out.append(WeekBook(b, "finished"))
        elif b.status == "abandoned" and inside(b.set_down_at):
            out.append(WeekBook(b, "set_down"))
        elif b.status in ("reading", "paused") and inside(b.started_at):
            out.append(WeekBook(b, "started"))
    order = {"finished": 0, "set_down": 1, "started": 2}
    # A ten first, then the strongest feeling, then by date.
    return sorted(out, key=lambda w: (order[w.state], w.book.intensity != 10,
                                      -(_top(w.book) or ("", 0))[1], w.book.title))


def _loudest(week: list[WeekBook]) -> str | None:
    score: dict[str, int] = {}
    for w in week:
        for slug, strength in w.book.emotions.items():
            score[slug] = score.get(slug, 0) + strength
    return max(score, key=lambda k: (score[k], k)) if score else None


def _usual(opened: list[Book]) -> str | None:
    """The feeling on the most books, all time; None while the shelf is small."""
    tagged = [b for b in opened if b.emotions]
    if len(tagged) < USUAL_MIN_TAGGED:
        return None
    count: dict[str, int] = {}
    for b in tagged:
        for slug in b.emotions:
            count[slug] = count.get(slug, 0) + 1
    return max(count, key=lambda k: (count[k], k))


def _this_week(week, opened, start, end, voice, back, period):
    """The issue's first section: the week in a few sentences, strongest first,
    and the week's books for the page to show. Always present for a reader with
    books; a quiet week says so plainly."""
    def line(key, **f):
        return _fill(copy.WEEK[key][voice], **f)

    def day(d):
        return DAYS[d.weekday()]

    finished = [w.book for w in week if w.state == "finished"]
    downs = [w.book for w in week if w.state == "set_down"]
    started = [w.book for w in week if w.state == "started"]
    ids = {w.book.id for w in week}
    older = [b for b in opened if b.id not in ids and b.felt_at and start <= b.felt_at < end]

    lines = [line("back")] if back and week else []
    for i, b in enumerate(finished[:3]):
        top = _top(b)
        key = ("finished_ten" if b.intensity == 10 else "finished_felt" if top else "finished_unfelt") if i == 0 \
            else ("then_felt" if top else "then_unfelt")
        lines.append(line(key, book=b.title, day=day(b.finished_at), emotion=_ename(top[0]) if top else ""))
    authors: dict[str, int] = {}
    for w in week:
        if w.book.author:
            authors[w.book.author] = authors.get(w.book.author, 0) + 1
    author, n = max(authors.items(), key=lambda kv: (kv[1], kv[0]), default=(None, 0))
    if n >= 2:
        lines.append(line("same_author", N=_num(n).capitalize(), author=author))
    for b in downs[:1]:
        lines.append(line("set_down", book=b.title, day=day(b.set_down_at)))
    if started:
        lines.append(line("started_one", book=started[0].title, day=day(started[0].started_at)))
        if len(started) > 1:
            lines.append(line("started_also", books=_titles([b.title for b in started[1:3]])))
    if older:
        lines.append(line("older_one", book=older[0].title) if len(older) == 1
                     else line("older", k=_num(len(older))))
    quiet = not week and not older
    if quiet:
        still = sorted((b for b in opened if b.status in ("reading", "paused")),
                       key=lambda b: b.started_at or b.created_at.date(), reverse=True)
        lines.append(line("quiet_open", book=still[0].title) if still else line("quiet"))
    lines = lines[:MAX_WEEK_LINES]

    if any(b.intensity == 10 for b in finished):
        event, book = "ten", next(b for b in finished if b.intensity == 10)
    elif back and week:
        event, book = "back", week[0].book
    elif len(finished) >= 2:
        event, book = "finished_many", finished[0]
    elif finished:
        event, book = "finished_one", finished[0]
    elif downs:
        event, book = "set_down", downs[0]
    elif started:
        event, book = "started", started[0]
    else:
        event, book = "quiet", None
    headline = _fill(copy.HEADLINES[event][voice], book=book.title if book else "",
                     N=_num(len(finished)).capitalize())
    story = [ln for ln in lines if ln != line("back")]
    tease = story[0] if story else lines[0]
    shown = [{"entry_id": w.book.id, "title": w.book.title, "cover_url": w.book.cover_url,
              "state": w.state, "day": day({"finished": w.book.finished_at, "set_down": w.book.set_down_at,
                                            "started": w.book.started_at}[w.state]),
              "emotion": (_top(w.book) or (None, None))[0], "strength": (_top(w.book) or (None, None))[1]}
             for w in week]
    s = _section("this_week", "\n".join(lines), f"/digest/{period}#this_week", tease,
                 headline=headline, event=event, books=shown, older=len(older),
                 start=start.isoformat(), end=(end - timedelta(days=1)).isoformat())
    return s, quiet


def _change(week, opened, v2, prev, reads_for, start, today, voice):
    """The one real change this week, or None. Ranked; the first that holds wins."""
    week_ids = {w.book.id for w in week}
    before = [b for b in opened if b.id not in week_ids]
    arche = ((v2 or {}).get("archetype") or {}) if (v2 or {}).get("enough") else {}

    def say(kind, link, **f):
        return _section("change", _fill(copy.CHANGE[kind][voice], **f), link, change=kind)

    if prev.get("archetype_id") and arche.get("id") and prev["archetype_id"] != arche["id"]:
        return say("archetype", "/?view=dna", old=prev.get("archetype_name") or prev["archetype_id"],
                   new=arche.get("name"))
    tens = [w.book for w in week if w.state == "finished" and w.book.intensity == 10]
    if tens:
        last = max((b.finished_at for b in before if b.intensity == 10 and b.finished_at
                    and b.finished_at < start), default=None)
        if last:
            return say("ten_since", f"/?entry={tens[0].id}", book=tens[0].title, when=_when(last, today))
        return say("ten_first", f"/?entry={tens[0].id}", book=tens[0].title)
    seen = {slug for b in before for slug in b.emotions}
    firsts = sorted(((slug, strength, w.book) for w in week for slug, strength in w.book.emotions.items()
                     if slug not in seen), key=lambda t: (-t[1], t[0]))
    if firsts and before:          # on a first-ever book, everything is a first
        slug, _, book = firsts[0]
        return say("first_feeling", f"/?entry={book.id}", emotion=_ename(slug).capitalize(), book=book.title)
    loud, usual = _loudest(week), _usual(opened)
    if loud and usual and loud != usual:
        return say("differs", "/?view=dna", week_emotion=_ename(loud), usual=_ename(usual))
    season = (v2 or {}).get("season") or {}
    if prev.get("season_id") and season.get("id") and season["id"] != prev["season_id"]:
        return say("season", "/?view=dna", archetype=season.get("name"))
    downs = [w.book for w in week if w.state == "set_down"]
    if downs:
        last = max((b.set_down_at for b in before if b.set_down_at and b.set_down_at < start), default=None)
        if last:
            return say("set_down_since", f"/?entry={downs[0].id}", book=downs[0].title, when=_when(last, today))
    stated = [x for x in (reads_for or []) if x in EMOTIONS_BY_SLUG]
    felt = {slug for w in week for slug in w.book.emotions}
    had = set(prev.get("week_feelings") or [])
    if stated and felt and prev and not prev.get("quiet"):
        got = [x for x in stated if x in felt]
        if got and not any(x in had for x in stated):
            return say("gap_closed", "/?view=dna", stated=_ename(got[0]))
        lost = [x for x in stated if x in had]
        if not got and lost:
            return say("gap_opened", "/?view=dna", stated=_ename(lost[0]))
    return None


def _past_matched(week, opened, history, today, period):
    """A note from the reader's past self, tied to this week when it can be: a
    book by the same author, then one with the same top feeling; otherwise the
    one nearest an anniversary. Only the book is named; the page reads the note
    live, so an edited or deleted note reads as it is now."""
    recent = {h.get("past_entry_id") for h in history[:12]}
    week_ids = {w.book.id for w in week}
    noted = [b for b in opened if b.note and b.id not in recent and b.id not in week_ids
             and (today - b.day).days >= PAST_MIN_DAYS]
    if not noted:
        return None
    authors = {w.book.author for w in week if w.book.author}
    tops = {(_top(w.book) or (None,))[0] for w in week} - {None}
    oldest_first = sorted(noted, key=lambda b: b.day)

    def miss(b):  # distance from the nearest anniversary
        return min(abs((today - b.day).days - a) for a in ANNIVERSARIES)
    how, b = "plain", None
    for key, match in (("author", lambda b: b.author in authors),
                       ("emotion", lambda b: (_top(b) or (None,))[0] in tops)):
        b = next((x for x in oldest_first if match(x)), None)
        if b:
            how = key
            break
    if b is None:
        b = min(noted, key=lambda b: (miss(b), -(today - b.day).days))
    when = _ago((today - b.day).days)
    intro = _fill(copy.PAST_INTROS[how], When=when.capitalize(), book=b.title, author=b.author or "",
                  emotion=_ename(_top(b)[0]) if _top(b) else "")
    s = _section("past_self", intro, f"/digest/{period}#past_self", intro,
                 entry_id=b.id, book=b.title, when=when, how=how)
    s["anniversary"] = miss(b) <= ANNIVERSARY_SLACK
    return s


def _kinds(payload: dict) -> set[str]:
    return {s["kind"] for s in (payload or {}).get("sections") or []}


# ── Assembly ──────────────────────────────────────────────────────────────────

# The back pages, in the order they're offered. At most two per issue, and none
# that the last issue carried, so the back of the magazine changes every week.
BACK_PAGES = ["archetype_letter", "while_away", "drift", "weather", "emotion_of_week"]
MAX_BACK = 2


def build_digest(*, name: str, books: list[Book], v2: dict | None, history: list[dict],
                 period: str, today: date, outside: dict | None = None,
                 question_answers: int | None = None, voice: str = "playful",
                 reads_for: list[str] | None = None) -> dict:
    """The week's digest for one reader, or {"skipped": True} on a rest week.

    The issue opens on the reader's own week ("this week"), then the one thing
    that changed (if anything did), a line from their past self chosen to match
    the week, up to two back pages that weren't in last week's issue, and the
    weekly question.

    ``history`` is this reader's past digest payloads, newest first.
    ``outside`` is shelf_news.gather()'s result (Wikidata + page views), or None.
    ``question_answers`` is how many readers shared an answer to last week's
    question; None leaves the weekly question out.
    ``voice`` is "playful" or "plain": the same facts, with or without teasing.
    """
    voice = voice if voice in ("playful", "plain") else "playful"
    opened = [b for b in books if b.opened]
    enough = bool(v2 and v2.get("enough"))
    archetype_meta = (v2 or {}).get("archetype") if enough else None
    archetype = next((a for a in ARCHETYPES if archetype_meta and a["id"] == archetype_meta["id"]), None)
    season = (v2 or {}).get("season") or {}
    prev = (history[0].get("facts") or {}) if history else {}

    zero_streak = 0
    for h in history:
        if not h.get("zero_books"):
            break
        zero_streak += 1
    zero = not books
    # After six weeks at zero, every other week: a reminder, never a nag.
    if zero and zero_streak >= 6 and zero_streak % 2 == 1:
        return {"skipped": True, "zero_books": True}

    quiet_streak = 0
    for h in history:
        if not (h.get("facts") or {}).get("quiet"):
            break
        quiet_streak += 1

    start = today - timedelta(days=7)
    week = week_books(opened, start, today)
    sections = []
    quiet = False
    if opened:
        tw, quiet = _this_week(week, opened, start, today, voice, quiet_streak >= QUIET_FOR_BACK, period)
        if quiet and quiet_streak >= QUIET_SKIP_FROM and quiet_streak % 2 == 0:
            return {"skipped": True, "zero_books": False, "facts": {"quiet": True}}
        sections.append(tw)

    current = ((v2 or {}).get("profiles") or {}).get("current") or {}
    top_emotion = _ename(max(current, key=current.get)) if current else None
    eow = emotion_of_week(today - timedelta(days=today.weekday()))

    # What changed: the reveal itself, else the strongest real change this week.
    def ever(kind):   # led an old issue, or sat anywhere in a newer one
        return any(h.get("lead") == kind or kind in _kinds(h) for h in history)
    if enough and archetype_meta and ever("dna_waiting") and not ever("revealed"):
        sections.append(_section("revealed", _fill(copy.REVEALED, archetype=archetype_meta["name"]),
                                 "/?view=dna", copy.REVEALED_TEASE, archetype=archetype_meta["id"]))
    elif week and not quiet:
        change = _change(week, opened, v2, prev, reads_for, start, today, voice)
        if change:
            sections.append(change)

    past = _past_matched(week, opened, history, today, period)
    if past:
        sections.append(past)

    if not enough:
        # Until the DNA can be read, the nudge towards it is the first back page.
        sections.append(_waiting(books, v2, zero_streak))

    last = _kinds(history[0]) if history else set()
    month = today.strftime("%Y-%m")
    letter_this_month = any(h.get("letter_month") == month for h in history[:6])
    arche_changed = any(s["kind"] == "change" and s["data"].get("change") == "archetype" for s in sections)
    offers = {
        # The archetype's letter comes once a month, and whenever the archetype changes.
        "archetype_letter": _letter(archetype["id"] if archetype else "unwritten", name, books,
                                    top_emotion or _ename(eow), history, period)
        if opened and (arche_changed or not letter_this_month) else None,
        "while_away": _while_away(opened, today, _shelf_news(opened, outside, today), history),
        "drift": _drift(v2) if enough else None,
        "weather": _weather(opened, today, archetype, period),
        "emotion_of_week": _emotion_week(opened, eow, period),
    }
    room = MAX_BACK - (0 if enough else 1)
    for kind in BACK_PAGES:
        sec = offers.get(kind)
        if room <= 0:
            break
        if not sec or (kind in last and kind != "archetype_letter"):
            continue
        if kind == "drift" and not sec.get("notable"):
            continue
        sections.append(sec)
        room -= 1
    # The weekly question: a different question every week, for everyone.
    if question_answers is not None:
        sections.append(_question(period, question_answers))

    if not sections:          # an empty shelf: the DNA nudge and the feeling of the week
        sections = [_waiting(books, v2, zero_streak), _emotion_week(opened, eow, period)]

    lead = sections[0]
    kinds = {s["kind"] for s in sections}
    unfelt = next((w.book for w in week if w.state == "finished" and not w.book.emotions), None)
    if unfelt:
        action = {"label": _fill(copy.ACTIONS["feel_book"], book=unfelt.title),
                  "link": f"/?entry={unfelt.id}", "section": "action"}
    elif "emotion_of_week" in kinds and opened:
        e = next(s for s in sections if s["kind"] == "emotion_of_week")["data"]["emotion"]
        action = {"label": _fill(copy.ACTIONS["tag_emotion"], emotion=_ename(e)),
                  "link": f"/digest/{period}#emotion_of_week", "section": "action"}
    elif past and lead["kind"] != "this_week":
        action = {"label": _fill(copy.ACTIONS["retag"], book=past["data"]["book"]),
                  "link": f"/?entry={past['data']['entry_id']}", "section": "action"}
    elif not any(b.status in ("reading", "paused") for b in opened):
        action = {"label": copy.ACTIONS["add_book"], "link": "/?add=1", "section": "action"}
    else:
        # Nothing small is left to ask that the page doesn't already offer
        # (the past note has its own re-tag button): no action this week.
        action = None

    if lead["kind"] == "this_week":
        subject_text, subject_id = lead["data"]["headline"], f"tw-{lead['data']['event']}"
    else:
        recent_subjects = {h.get("subject_id") for h in history[:8]}
        subjects = copy.SUBJECTS[lead["kind"]]
        subject = next((x for x in subjects if x["id"] not in recent_subjects), None)
        if subject is None:   # every one used inside 8 weeks: the least recent
            last_seen = {h.get("subject_id"): i for i, h in reversed(list(enumerate(history)))}
            subject = max(subjects, key=lambda x: last_seen.get(x["id"], 10**6))
        d = lead["data"]
        subject_text = _fill(subject["text"], name=name, book=d.get("book", ""), when=d.get("when", ""),
                             emotion=_ename(d["emotion"]) if d.get("emotion") else (top_emotion or ""))
        subject_id = subject["id"]

    lead["button"] = copy.BUTTONS[lead["kind"]]
    letter = next((s for s in sections if s["kind"] == "archetype_letter"), None)
    return {
        "period": period,
        "lead": lead["kind"],
        "voice": voice,
        "subject": subject_text,
        "subject_id": subject_id,
        "intro": None,
        "sections": sections,
        "action": action,
        "letter_id": letter["data"]["letter_id"] if letter else None,
        "letter_month": month if letter else None,
        "past_entry_id": past["data"]["entry_id"] if past else None,
        "news_id": next((s["data"].get("news_id") for s in sections if s["kind"] == "while_away"), None),
        "zero_books": zero,
        # What the next issue compares against. Never shown.
        "facts": {"quiet": quiet, "week_feelings": sorted({x for w in week for x in w.book.emotions}),
                  "archetype_id": (archetype_meta or {}).get("id"),
                  "archetype_name": (archetype_meta or {}).get("name"),
                  "season_id": season.get("id")},
    }


# ── Scheduling ────────────────────────────────────────────────────────────────

def due_at(prefs: NotificationPrefs | None, now: datetime) -> datetime:
    """The most recent moment this reader's digest was due (their day and hour)."""
    try:
        tz = ZoneInfo(prefs.timezone if prefs else "UTC")
    except Exception:
        tz = ZoneInfo("UTC")
    day = prefs.digest_day if prefs else 6
    hour = prefs.digest_hour if prefs else 9
    local = now.astimezone(tz)
    due = (local - timedelta(days=(local.weekday() - day) % 7)).replace(
        hour=hour, minute=0, second=0, microsecond=0)
    if due > local:
        due -= timedelta(days=7)
    return due


def period_of(due: datetime) -> str:
    y, w, _ = due.isocalendar()
    return f"{y}-{w:02d}"


async def load_reader(db: AsyncSession, user: User) -> tuple[list[Book], dict | None, list[dict]]:
    """Shelf, DNA and past digests: everything build_digest reads."""
    from app.services.dna_service import cache_is_current, compute_and_cache

    entries = (await db.execute(
        select(BookEntry).options(selectinload(BookEntry.emotions), selectinload(BookEntry.reads))
        .where(BookEntry.user_id == user.id)
    )).scalars().all()
    v2 = user.cached_dna_v2 if await cache_is_current(db, user) else await compute_and_cache(db, user)
    rows = (await db.execute(
        select(NotificationDigest).where(NotificationDigest.user_id == user.id)
        .order_by(NotificationDigest.sent_at.desc())
    )).scalars().all()
    history = [{**(r.payload or {}), "lead": r.lead} for r in rows]
    return [book_from_entry(e) for e in entries], v2, history


async def build_for(db: AsyncSession, user: User, period: str, today: date, outside: dict | None = None) -> dict:
    from sqlalchemy import func
    from app.models.digest_extra import QuestionAnswer

    books, v2, history = await load_reader(db, user)
    shared = (await db.execute(select(func.count(QuestionAnswer.id)).where(
        QuestionAnswer.period == previous_period(period), QuestionAnswer.share.is_(True)))).scalar() or 0
    prefs = (await db.execute(select(NotificationPrefs).where(
        NotificationPrefs.user_id == user.id))).scalar_one_or_none()
    return build_digest(name=user.display_name or user.username, books=books, v2=v2,
                        history=history, period=period, today=today, outside=outside,
                        question_answers=shared, voice=prefs.recap_voice if prefs else "playful",
                        reads_for=user.reads_for)


async def outside_for(user_id, today: date, *, network: bool = True) -> dict:
    """Outside data for this reader's recent opened books. Network unless
    network=False; call it outside any transaction. Never raises."""
    from app.database import async_session
    from app.services.shelf_news import MAX_BOOKS, gather

    async with async_session() as db:
        rows = (await db.execute(
            select(BookEntry.id, BookEntry.title, BookEntry.author)
            .where(BookEntry.user_id == user_id, BookEntry.status != "want_to_read")
            .order_by(BookEntry.created_at.desc()).limit(MAX_BOOKS)
        )).all()
    return await gather([{"entry_id": str(i), "title": t, "author": a} for i, t, a in rows], today,
                        network=network)


async def deliver_one(user: User, prefs: NotificationPrefs | None, now: datetime, *, force: bool = False) -> bool:
    """Build this reader's due digest and deliver it in-app (+ a push). True if delivered.

    Claiming the week, building and notifying happen in ONE transaction. If any
    of it fails, nothing is kept and the next tick (15 minutes later) tries again,
    until the digest would be more than 36 hours late. A failed push is retried
    separately by the push sweeper (notification_service.sweep_deferred_pushes).
    """
    from app.database import async_session
    from app.services.notification_service import notify

    due = now if force else due_at(prefs, now)
    if not force and now - due > LATE_LIMIT:
        return False
    period = period_of(due)
    async with async_session() as db:
        if (await db.execute(select(NotificationDigest.id).where(
                NotificationDigest.user_id == user.id, NotificationDigest.period == period))).scalar_one_or_none():
            return False
    outside = await outside_for(user.id, due.date())     # network, outside the transaction
    async with async_session() as db:
        async with db.begin():
            exists = (await db.execute(select(NotificationDigest.id).where(
                NotificationDigest.user_id == user.id, NotificationDigest.period == period))).scalar_one_or_none()
            if exists:
                return False
            user = await db.get(User, user.id)
            d = await build_for(db, user, period, due.date(), outside)
            db.add(NotificationDigest(user_id=user.id, period=period, payload=d,
                                      lead=None if d.get("skipped") else d["lead"], subject=d.get("subject")))
            await db.flush()      # IntegrityError here = another worker claimed it
            if d.get("skipped"):
                return False
            n = await notify(db, user.id, TIER_DIGEST, "weekly_digest", payload={
                "period": period, "subject": d["subject"], "tease": d["sections"][0]["tease"]})
    return n is not None


async def run_due_digests(now: datetime | None = None, *, force: bool = False) -> int:
    """Deliver every digest that is due. Returns how many went out."""
    from app.database import async_session

    now = now or datetime.now(timezone.utc)
    async with async_session() as db:
        rows = (await db.execute(
            select(User, NotificationPrefs).outerjoin(NotificationPrefs, NotificationPrefs.user_id == User.id)
        )).all()
    sent = 0
    for user, prefs in rows:
        if prefs is not None and not prefs.digest_enabled:
            continue
        try:
            if await deliver_one(user, prefs, now, force=force):
                sent += 1
        except IntegrityError:
            continue
        except Exception:
            logger.exception("Digest failed for user %s; retrying next tick", user.id)
    return sent


def missing_copy() -> list[str]:
    return copy.missing_copy(EMOTION_SLUGS, [a["id"] for a in ARCHETYPES])

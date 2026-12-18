"""First-party usage events and the Admin funnel (handoff E).

Privacy: an event is a name, a time and, at most, the scalars EVENTS allows for
it. Nothing a reader wrote is ever recorded. No third party sees any of it.
"""

import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.book_entry import BookEntry, EntryEmotion
from app.models.event import Event
from app.models.user import User

# name -> {prop: allowed type, or a tuple of allowed values}
EVENTS: dict[str, dict] = {
    "signup_completed": {},
    "book_saved": {"has_feelings": bool, "book_count": int},
    "feeling_added": {"count": int},
    "dna_first_shown": {"book_count": int},
    "dna_opened": {},
    "book_page_opened": {},
    "journal_unlocked": {},
    "digest_opened": {"source": ("app", "push")},
    "digest_section_tapped": {"section": str},
    "library_imported": {"book_count": int},
}
# What the app may send itself; the rest are recorded where the server does the thing.
CLIENT_EVENTS = {"dna_opened", "book_page_opened", "journal_unlocked"}

RETENTION_DAYS = 396  # 13 months: this month last year stays comparable


def clean_props(name: str, props: dict) -> dict:
    """The props EVENTS allows for this event, or ValueError. Strings are capped
    and only ever carry a section kind or a source, never reader text."""
    if name not in EVENTS:
        raise ValueError(f"unknown event {name!r}")
    allowed = EVENTS[name]
    extra = set(props) - set(allowed)
    if extra:
        raise ValueError(f"props not allowed on {name}: {sorted(extra)}")
    for k, v in props.items():
        rule = allowed[k]
        ok = v in rule if isinstance(rule, tuple) else (
            type(v) is rule and (rule is not str or len(v) <= 30))
        if not ok:
            raise ValueError(f"bad value for {name}.{k}")
    return props


async def record(db: AsyncSession, user_id: uuid.UUID, name: str, **props) -> None:
    db.add(Event(user_id=user_id, name=name, props=clean_props(name, props)))


async def book_count(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Books opened (anything but want_to_read), the count DNA and the funnel use."""
    return (await db.execute(select(func.count()).select_from(BookEntry).where(
        BookEntry.user_id == user_id, BookEntry.status != "want_to_read"))).scalar_one()


async def delete_old(db: AsyncSession, now: datetime) -> int:
    res = await db.execute(delete(Event).where(Event.created_at < now - timedelta(days=RETENTION_DAYS)))
    return res.rowcount or 0


async def funnel(db: AsyncSession, month: str | None = None) -> dict:
    """Of the readers who signed up (in `month`, YYYY-MM, if given): how many
    reached 1 book, 3 books, 5 books with a feeling (DNA), and came back in
    week 2 (any event or book added 7–14 days after sign-up).

    The book steps are read from the shelf, so they cover every account. Week 2
    can only see events since they began; before that it counts books added."""
    users = select(User.id, User.created_at)
    if month:
        start = datetime.strptime(month, "%Y-%m").replace(tzinfo=timezone.utc)
        end = (start + timedelta(days=32)).replace(day=1)
        users = users.where(User.created_at >= start, User.created_at < end)
    users = users.cte("u")

    books = (select(BookEntry.user_id, func.count().label("n"))
             .where(BookEntry.status != "want_to_read").group_by(BookEntry.user_id).cte("b"))
    felt = (select(BookEntry.user_id, func.count(func.distinct(BookEntry.id)).label("n"))
            .join(EntryEmotion, EntryEmotion.entry_id == BookEntry.id)
            .where(BookEntry.status != "want_to_read").group_by(BookEntry.user_id).cte("f"))

    def in_week2(col_user, col_time):
        return and_(col_user == users.c.id,
                    col_time >= users.c.created_at + timedelta(days=7),
                    col_time < users.c.created_at + timedelta(days=14))

    back = or_(
        select(Event.id).where(in_week2(Event.user_id, Event.created_at)).exists(),
        select(BookEntry.id).where(in_week2(BookEntry.user_id, BookEntry.created_at)).exists(),
    )
    n_books = func.coalesce(books.c.n, 0)
    row = (await db.execute(
        select(func.count(),
               func.count().filter(n_books >= 1),
               func.count().filter(n_books >= 3),
               func.count().filter(func.coalesce(felt.c.n, 0) >= 5),
               func.count().filter(back))
        .select_from(users)
        .outerjoin(books, books.c.user_id == users.c.id)
        .outerjoin(felt, felt.c.user_id == users.c.id)
    )).one()
    labels = ["Signed up", "1 book", "3 books", "5 books with a feeling (DNA)", "Came back in week 2"]
    keys = ["signed_up", "one_book", "three_books", "dna", "week2"]

    # The first week (G): how fast new readers get somewhere. Day one counts
    # books opened in their first 24 hours, an import included, so imports are
    # counted beside it. DNA in a week can only see dna_first_shown since E.
    def within(col_user, col_time, days):
        return and_(col_user == users.c.id, col_time < users.c.created_at + timedelta(days=days))

    day_one = select(BookEntry.id).where(
        within(BookEntry.user_id, BookEntry.created_at, 1), BookEntry.status != "want_to_read").exists()
    dna_week = select(Event.id).where(
        within(Event.user_id, Event.created_at, 7), Event.name == "dna_first_shown").exists()
    imported = select(Event.id).where(
        Event.user_id == users.c.id, Event.name == "library_imported").exists()
    week = (await db.execute(
        select(func.count().filter(day_one), func.count().filter(imported), func.count().filter(dna_week))
        .select_from(users))).one()
    week_labels = ["Logged a book on day one", "Imported a library", "Saw their DNA within 7 days"]
    week_keys = ["day_one_book", "imported", "dna_in_week"]
    return {"month": month,
            "steps": [{"key": k, "label": l, "count": n} for k, l, n in zip(keys, labels, row)],
            "first_week": [{"key": k, "label": l, "count": n}
                           for k, l, n in zip(week_keys, week_labels, week)]}


async def counts(db: AsyncSession, days: int = 30) -> list[dict]:
    """How often each event happened, and for how many readers, over `days` days."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (await db.execute(
        select(Event.name, func.count(), func.count(func.distinct(Event.user_id)))
        .where(Event.created_at >= since).group_by(Event.name))).all()
    got = {n: (c, r) for n, c, r in rows}
    return [{"name": n, "count": got.get(n, (0, 0))[0], "readers": got.get(n, (0, 0))[1]} for n in EVENTS]

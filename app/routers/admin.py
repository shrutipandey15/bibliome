"""
Admin endpoints — protected by is_admin flag.
Provides: dashboard stats, user list, user management, DB health.
"""

import uuid
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import String, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.database import get_db
from app.middleware.auth import get_current_user
from app.services.auth_service import delete_expired_refresh_tokens
from app.services.moderation import list_open_reports, resolve_target
from app.services.digest_service import build_for, due_at, missing_copy, period_of, run_due_digests
from app.models.audit_log import AuditLog
from app.models.book import Book
from app.models.book_entry import BookEntry
from app.models.dna_snapshot import DNASnapshot
from app.models.echo import Echo
from app.models.refresh_token import RefreshToken
from app.models.social import Report
from app.models.user import User

router = APIRouter(prefix="/admin", tags=["admin"])


# ── Admin guard ──

async def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if not current_user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Admin access required")
    return current_user

async def _audit(
    db: AsyncSession,
    admin: User,
    action: str,
    target_type: str,
    target_id: str | None = None,
    detail: str | None = None,
) -> None:
    """Log an admin action."""
    log = AuditLog(
        admin_id=admin.id,
        admin_username=admin.username,
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=detail,
    )
    db.add(log)
    await db.flush()
class DashboardStats(BaseModel):
    total_users: int
    total_entries: int
    total_echoes: int
    total_dna_generated: int
    users_last_7d: int
    entries_last_7d: int
    db_size_mb: float
    expired_refresh_tokens: int
    catalog_books: int
    # Median books logged per user with at least one: the total is dominated by
    # whoever imported most, and the median is the reader it can't move (#43).
    median_books_per_reader: float
    # Distinct targets with open reports — the moderation tab's badge reads this
    # off the dashboard load rather than paying for a second round trip.
    open_reports: int


class AdminUser(BaseModel):
    id: str
    username: str
    email: str
    display_name: str | None
    personality_type: str | None
    is_admin: bool
    book_count: int
    created_at: datetime
    last_active: datetime | None


class AdminUserDetail(AdminUser):
    profile_visibility: str
    is_public: bool
    dna_dirty: bool
    entries: list[dict]


# ── Dashboard ──

@router.get("/dashboard", response_model=DashboardStats)
async def dashboard(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    now = datetime.now(timezone.utc)
    week_ago = now - timedelta(days=7)

    total_users = (await db.execute(select(func.count(User.id)))).scalar_one()
    total_entries = (await db.execute(select(func.count(BookEntry.id)))).scalar_one()
    per_reader = select(func.count(BookEntry.id).label("n")).group_by(BookEntry.user_id).subquery()
    median_books = (await db.execute(
        select(func.coalesce(func.percentile_cont(0.5).within_group(per_reader.c.n), 0))
    )).scalar_one()
    total_echoes = (await db.execute(
        select(func.count(Echo.id))
    )).scalar_one()
    total_dna = (await db.execute(select(func.count(DNASnapshot.id)))).scalar_one()
    users_7d = (await db.execute(
        select(func.count(User.id)).where(User.created_at >= week_ago)
    )).scalar_one()
    entries_7d = (await db.execute(
        select(func.count(BookEntry.id)).where(BookEntry.created_at >= week_ago)
    )).scalar_one()

    # Catalog size
    try:
        catalog_books = (await db.execute(select(func.count(Book.id)))).scalar_one()
    except Exception:
        catalog_books = 0

    # DB size
    try:
        size_result = await db.execute(text(
            "SELECT pg_database_size(current_database()) / 1048576.0"
        ))
        db_size = round(size_result.scalar_one(), 2)
    except Exception:
        db_size = 0.0

    # Expired refresh tokens: what the cleanup deletes. Revoked, unexpired ones
    # are kept for reuse detection (auth_service.delete_expired_refresh_tokens).
    expired = (await db.execute(
        select(func.count(RefreshToken.id)).where(RefreshToken.expires_at < now)
    )).scalar_one()

    open_reports = (await db.execute(
        select(func.count(func.distinct(func.concat(
            Report.target_type, ":", func.cast(Report.target_id, String)
        )))).where(Report.status == "open")
    )).scalar_one()

    return DashboardStats(
        total_users=total_users,
        total_entries=total_entries,
        total_echoes=total_echoes,
        total_dna_generated=total_dna,
        users_last_7d=users_7d,
        entries_last_7d=entries_7d,
        db_size_mb=db_size,
        expired_refresh_tokens=expired,
        median_books_per_reader=float(median_books),
        catalog_books=catalog_books,
        open_reports=open_reports,
    )


# ── Users ──

@router.get("/users", response_model=list[AdminUser])
async def list_users(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    result = await db.execute(
        select(User).order_by(User.created_at.desc())
    )
    users = result.scalars().all()

    out = []
    for u in users:
        count_result = await db.execute(
            select(func.count(BookEntry.id)).where(BookEntry.user_id == u.id)
        )
        book_count = count_result.scalar_one()

        out.append(AdminUser(
            id=str(u.id),
            username=u.username,
            email=u.email,
            display_name=u.display_name,
            personality_type=u.personality_type,
            is_admin=u.is_admin,
            book_count=book_count,
            created_at=u.created_at,
            last_active=u.updated_at,
        ))
    return out


@router.get("/users/{user_id}", response_model=AdminUserDetail)
async def get_user_detail(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    result = await db.execute(
        select(User).where(User.id == user_id)
    )
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    entries_result = await db.execute(
        select(BookEntry)
        .options(selectinload(BookEntry.emotions))
        .where(BookEntry.user_id == user.id)
        .order_by(BookEntry.created_at.desc())
    )
    entries = entries_result.scalars().all()

    return AdminUserDetail(
        id=str(user.id),
        username=user.username,
        email=user.email,
        display_name=user.display_name,
        personality_type=user.personality_type,
        is_admin=user.is_admin,
        profile_visibility=user.profile_visibility,
        is_public=user.is_public,
        dna_dirty=user.dna_dirty,
        book_count=len(entries),
        created_at=user.created_at,
        last_active=user.updated_at,
        entries=[
            {
                "id": str(e.id),
                "title": e.title,
                "author": e.author,
                "intensity": e.intensity,
                "emotions": [em.emotion_id for em in e.emotions],
                "created_at": e.created_at.isoformat(),
            }
            for e in entries
        ],
    )


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_admin:
        raise HTTPException(status_code=400, detail="Cannot delete admin user")

    await _audit(db, admin, "delete_user", "user", str(user.id), f"Deleted user '{user.username}' ({user.email})")
    await db.delete(user)
    await db.flush()
    return {"message": f"User {user.username} deleted"}


# ── Moderation queue (B3.7) ──

class ResolveReportRequest(BaseModel):
    target_type: str
    target_id: uuid.UUID
    action: str  # "remove" | "dismiss"


class ModerationQueueItem(BaseModel):
    target_type: str
    target_id: str
    report_count: int
    categories: list[str]
    first_reported_at: str | None
    # Context to adjudicate on. `preview` and `author_handle` are None for
    # threads (private transcripts are not listed) and for deleted targets.
    target_exists: bool
    status: str | None
    author_handle: str | None
    preview: str | None
    truncated: bool = False
    participants: list[str] | None = None
    message_count: int | None = None


@router.get("/moderation/queue", response_model=list[ModerationQueueItem])
async def moderation_queue(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Open reports grouped by target, most-reported first."""
    return await list_open_reports(db)


@router.post("/moderation/resolve")
async def moderation_resolve(
    data: ResolveReportRequest,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Resolve a reported target: remove it, or dismiss the reports (restoring a held item)."""
    if data.action not in ("remove", "dismiss", "clear"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="action must be 'remove', 'dismiss' or 'clear'",
        )
    ok = await resolve_target(db, admin.id, data.target_type, data.target_id, data.action)
    if not ok:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Target not found")
    await _audit(db, admin, f"moderation_{data.action}", data.target_type, str(data.target_id), None)
    await db.flush()
    return {"status": data.action}


@router.post("/jobs/weekly-digest")
async def trigger_weekly_digest(
    admin: User = Depends(require_admin),
):
    """Deliver this week's digest to every reader now, ignoring their chosen day
    and hour. Still once per reader per week: anyone already sent is skipped."""
    sent = await run_due_digests(force=True)
    return {"digests_sent": sent}


@router.get("/digest/clicks")
async def digest_clicks(weeks: int = 8, db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)):
    """The digest's success metric: of the digests that carried a section, the
    share whose reader tapped through it. Counted per section type, and for when
    it led, over the last `weeks` weeks. Aggregates only, no readers."""
    from app.models.notification import DigestClick, NotificationDigest

    since = datetime.now(timezone.utc) - timedelta(weeks=min(max(weeks, 1), 52))
    rows = (await db.execute(select(NotificationDigest.id, NotificationDigest.lead, NotificationDigest.payload)
                             .where(NotificationDigest.sent_at >= since, NotificationDigest.lead.isnot(None)))).all()
    clicks: dict = {}
    if rows:
        for did, section in (await db.execute(select(DigestClick.digest_id, DigestClick.section)
                                              .where(DigestClick.digest_id.in_([r[0] for r in rows])))).all():
            clicks.setdefault(did, set()).add(section)
    kinds: dict[str, dict] = {}
    opened = 0
    for did, lead, payload in rows:
        tapped = clicks.get(did, set())
        opened += "open" in tapped
        for s in (payload or {}).get("sections", []):
            k = kinds.setdefault(s["kind"], {"kind": s["kind"], "shown": 0, "clicked": 0, "led": 0, "led_clicked": 0})
            k["shown"] += 1
            k["clicked"] += s["kind"] in tapped
            if s["kind"] == lead:
                k["led"] += 1
                k["led_clicked"] += s["kind"] in tapped
    return {"weeks": weeks, "digests": len(rows), "opened": opened,
            "sections": sorted(kinds.values(), key=lambda k: -(k["clicked"] / k["shown"]))}


@router.get("/events")
async def events_overview(month: str | None = None, days: int = 30,
                          db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)):
    """The sign-up funnel (optionally for one sign-up month, YYYY-MM) and how
    often each event happened over the last `days` days. Aggregates only."""
    from app.services import event_service
    from app.services.card_counts import web_counts

    if month:
        try:
            datetime.strptime(month, "%Y-%m")
        except ValueError:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="month is YYYY-MM")
    days = min(max(days, 1), 396)
    return {"funnel": await event_service.funnel(db, month), "days": days,
            "events": await event_service.counts(db, days),
            "web": await web_counts(db, days)}


@router.get("/answers/pending")
async def pending_answers(db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)):
    """Shared weekly-question notes waiting for review. No reader identity: the
    note is judged on what it says."""
    from app.services import question_service
    from app.services.digest_service import question_for

    return [{"id": a.id, "period": a.period, "question": question_for(a.period)["text"],
             "book_title": a.book_title, "note": a.note, "created_at": a.created_at}
            for a in await question_service.pending(db)]


class ReviewIn(BaseModel):
    approve: bool


@router.post("/answers/{answer_id}/review")
async def review_answer(answer_id: uuid.UUID, data: ReviewIn,
                        db: AsyncSession = Depends(get_db), admin: User = Depends(require_admin)):
    from app.services import question_service

    if not await question_service.review(db, answer_id, data.approve):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Nothing pending with that id")
    await _audit(db, admin, "answer_approved" if data.approve else "answer_rejected", "question_answer",
                 str(answer_id), None)
    return {"status": "approved" if data.approve else "rejected"}


@router.post("/jobs/daily-fact")
async def trigger_daily_fact(admin: User = Depends(require_admin)):
    """Send today's fact to every reader now, ignoring their hour. Still once
    per reader per day."""
    from app.services.fact_service import run_due_facts

    return {"facts_sent": await run_due_facts(force=True)}


@router.get("/digest/preview")
async def preview_digests(
    limit: int = 10,
    admin: User = Depends(require_admin),
):
    """This week's digest for the most recent readers, built but not delivered.

    Nothing is written: building may refresh a stale DNA cache, so it runs in its
    own session and rolls back. The digest itself holds no note text (the page
    reads notes live, for their owner only), so neither does this.
    """
    from app.database import async_session
    from app.models.notification import NotificationPrefs

    now = datetime.now(timezone.utc)
    out = []
    async with async_session() as db:
        rows = (await db.execute(
            select(User, NotificationPrefs).outerjoin(NotificationPrefs, NotificationPrefs.user_id == User.id)
            .order_by(User.created_at.desc()).limit(min(max(limit, 1), 50))
        )).all()
        for user, prefs in rows:
            due = due_at(prefs, now)
            from app.services.digest_service import outside_for
            # Known data only: live lookups take tens of seconds per reader and
            # belong to the real send, which runs in the background.
            d = await build_for(db, user, period_of(due), due.date(),
                                await outside_for(user.id, due.date(), network=False))
            out.append({"username": user.username, "due_at": due.isoformat(), "digest": d})
        await db.rollback()
    return {"missing_copy": missing_copy(), "readers": out}


# ── Maintenance ──

@router.post("/cleanup-tokens")
async def cleanup_tokens(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Delete expired refresh tokens now; the scheduled job does the same every
    six hours (background.clean_expired_tokens_forever)."""
    count = await delete_expired_refresh_tokens(db, datetime.now(timezone.utc))
    await _audit(db, admin, "cleanup_tokens", "tokens", None, f"Deleted {count} expired tokens")
    await db.flush()
    return {"deleted": count}


@router.get("/db-health")
async def db_health(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Check database health and connection pool."""
    try:
        await db.execute(text("SELECT 1"))
        size_result = await db.execute(text(
            "SELECT pg_database_size(current_database()) / 1048576.0 AS size_mb"
        ))
        size_mb = round(size_result.scalar_one(), 2)

        tables_result = await db.execute(text("""
            SELECT relname AS table, n_live_tup AS rows
            FROM pg_stat_user_tables
            ORDER BY n_live_tup DESC
        """))
        tables = [{"table": r[0], "rows": r[1]} for r in tables_result.fetchall()]

        return {
            "status": "healthy",
            "db_size_mb": size_mb,
            "tables": tables,
        }
    except Exception as e:
        return {"status": "unhealthy", "error": str(e)}


# ── Book Catalog ──

class AdminBook(BaseModel):
    id: str
    title: str
    author: str | None
    cover_url: str | None
    isbn_13: str | None
    isbn_10: str | None
    published_year: str | None
    source: str
    popularity: int
    cover_verified: bool
    created_at: datetime


class CatalogStats(BaseModel):
    total_books: int
    with_covers: int
    with_isbn: int
    verified_covers: int
    avg_popularity: float
    top_sources: dict[str, int]


@router.get("/catalog/stats", response_model=CatalogStats)
async def catalog_stats(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Get book catalog statistics."""
    total = (await db.execute(select(func.count(Book.id)))).scalar_one()
    with_covers = (await db.execute(
        select(func.count(Book.id)).where(Book.cover_url.isnot(None))
    )).scalar_one()
    with_isbn = (await db.execute(
        select(func.count(Book.id)).where(
            (Book.isbn_13.isnot(None)) | (Book.isbn_10.isnot(None))
        )
    )).scalar_one()
    verified = (await db.execute(
        select(func.count(Book.id)).where(Book.cover_verified == True)
    )).scalar_one()
    # Over books a reader added. Every search result is cached here at 0, so
    # averaging the whole catalog read ~0 while added books sat at 1–2 (#41).
    avg_pop = (await db.execute(
        select(func.coalesce(func.avg(Book.popularity), 0)).where(Book.popularity > 0)
    )).scalar_one()

    # Source breakdown
    source_result = await db.execute(
        select(Book.source, func.count(Book.id))
        .group_by(Book.source)
    )
    top_sources = {row[0]: row[1] for row in source_result.fetchall()}

    return CatalogStats(
        total_books=total,
        with_covers=with_covers,
        with_isbn=with_isbn,
        verified_covers=verified,
        avg_popularity=round(float(avg_pop), 1),
        top_sources=top_sources,
    )


@router.get("/catalog/books", response_model=list[AdminBook])
async def catalog_books(
    q: str | None = None,
    sort: str = "popular",  # popular, recent, title
    limit: int = 50,
    offset: int = 0,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Browse the book catalog with optional search and sorting."""
    stmt = select(Book)

    if q:
        pattern = f"%{q.lower()}%"
        stmt = stmt.where(
            (func.lower(Book.title).like(pattern))
            | (func.lower(Book.author).like(pattern))
            | (Book.isbn_13.like(f"%{q}%"))
        )

    if sort == "popular":
        stmt = stmt.order_by(Book.popularity.desc(), Book.title)
    elif sort == "recent":
        stmt = stmt.order_by(Book.created_at.desc())
    elif sort == "title":
        stmt = stmt.order_by(Book.title)
    else:
        stmt = stmt.order_by(Book.popularity.desc())

    stmt = stmt.offset(offset).limit(limit)
    result = await db.execute(stmt)
    books = result.scalars().all()

    return [
        AdminBook(
            id=str(b.id),
            title=b.title,
            author=b.author,
            cover_url=b.cover_url,
            isbn_13=b.isbn_13,
            isbn_10=b.isbn_10,
            published_year=b.published_year,
            source=b.source,
            popularity=b.popularity,
            cover_verified=b.cover_verified,
            created_at=b.created_at,
        )
        for b in books
    ]


@router.delete("/catalog/books/{book_id}")
async def delete_catalog_book(
    book_id: str,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """Remove a book from the catalog."""
    result = await db.execute(select(Book).where(Book.id == book_id))
    book = result.scalar_one_or_none()
    if not book:
        raise HTTPException(status_code=404, detail="Book not found")
    await _audit(db, admin, "delete_catalog_book", "book", str(book.id), f"Removed '{book.title}' from catalog")
    await db.delete(book)
    await db.flush()
    return {"message": f"'{book.title}' removed from catalog"}
class AuditLogEntry(BaseModel):
    id: str
    admin_username: str
    action: str
    target_type: str
    target_id: str | None
    detail: str | None
    created_at: datetime


@router.get("/audit-log", response_model=list[AuditLogEntry])
async def get_audit_log(
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
):
    """View recent admin actions."""
    result = await db.execute(
        select(AuditLog)
        .order_by(AuditLog.created_at.desc())
        .limit(limit)
    )
    logs = result.scalars().all()
    return [
        AuditLogEntry(
            id=str(log.id),
            admin_username=log.admin_username,
            action=log.action,
            target_type=log.target_type,
            target_id=log.target_id,
            detail=log.detail,
            created_at=log.created_at,
        )
        for log in logs
    ]
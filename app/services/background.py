"""
Background DNA recalculation.

Scheduled via FastAPI ``BackgroundTasks`` so it runs *after* the request's
transaction has committed (B1.6 / P2-1). Because it opens its own session only
once the triggering entry is durably committed, it always reads the post-write
state — it can no longer cache a profile that excludes the entry that triggered
it. Cache invalidation goes through the single ``invalidate_dna`` helper (B1.3).
"""

import asyncio
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from app.database import async_session
from app.models.user import User
from app.services.auth_service import delete_expired_refresh_tokens
from app.services import event_service
from app.services.dna_service import compute_and_cache, maybe_snapshot_and_notify
from app.services.resonance_service import refresh_matches_for_user

logger = logging.getLogger("bibliome.background")

# Track in-flight recalculations per user — prevents redundant concurrent DB work
_recalc_running: set[uuid.UUID] = set()
# Users whose write landed WHILE a recalc was in flight, with whether the re-run
# may announce a shift (False if ANY queued write was an import). Dropping those requests
# is what froze a reader's DNA: the in-flight pass had already read the shelf, so
# its cache misses the new entry, yet it still clears `dna_dirty` — and
# /dna/profile trusts that flag, so the stale card is served until some later
# write happens to recalc alone.
_recalc_pending: dict[uuid.UUID, bool] = {}
_resonance_running: set[uuid.UUID] = set()


async def recalculate_dna(user_id: uuid.UUID, notify_shift: bool = True) -> None:
    """
    Recalculate and cache DNA profile for a user.
    Runs in background — uses its own DB session.
    Coalesces: a request arriving mid-recalc is deferred, not dropped — it runs
    once the in-flight pass finishes, over the now-committed shelf.
    """
    if user_id in _recalc_running:
        # Not a duplicate — a write the in-flight pass may not have seen. Re-run
        # after it finishes rather than dropping it.
        _recalc_pending[user_id] = _recalc_pending.get(user_id, True) and notify_shift
        logger.debug("DNA recalc already running for user %s, queued a re-run", user_id)
        return
    _recalc_running.add(user_id)
    try:
        async with async_session() as db:
            async with db.begin():
                user = (await db.execute(
                    select(User).where(User.id == user_id)
                )).scalar_one_or_none()
                if not user:
                    return

                # Recompute both payloads (private Phase-7 + public signature) and
                # capture a snapshot if the reader has moved far enough (B7.4).
                v2 = await compute_and_cache(db, user)
                await maybe_snapshot_and_notify(db, user, notify_shift=notify_shift)
                # An import that changes the archetype is our catching up, not a
                # shift the reader lived through: no card for it either.
                if not notify_shift and v2.get("archetype"):
                    user.dna_seen_archetype = v2["archetype"]["id"]

                logger.debug(
                    "Recalculated DNA for user %s (%d books)",
                    user.username, v2.get("book_count", 0),
                )

        from app.utils.cache import invalidate_dna
        await invalidate_dna(user_id)

    except Exception as e:
        logger.error("Background DNA recalculation failed for user %s: %s", user_id, e)
    finally:
        _recalc_running.discard(user_id)

    if user_id in _recalc_pending:
        queued_notify = _recalc_pending.pop(user_id)
        await recalculate_dna(user_id, notify_shift=queued_notify)


async def recompute_resonance(user_id: uuid.UUID) -> None:
    """Refresh this reader's resonance matches after they wrote an entry.

    Runs post-commit in its own session for the same reason as the DNA recalc:
    the entry that triggered it has to be durable before the self-join can see
    it. Matching is never done on the read path — this task and the nightly
    sweep (``scripts/refresh_resonance.py``) are the only writers.

    Failure here is non-fatal by design: a missing suggestion is a quiet gap the
    next sweep closes, not a reason to fail the write that triggered it.
    """
    if user_id in _resonance_running:
        logger.debug("Resonance refresh already running for user %s, skipping", user_id)
        return
    _resonance_running.add(user_id)
    try:
        async with async_session() as db:
            async with db.begin():
                created = await refresh_matches_for_user(db, user_id)
            if created:
                logger.debug("Resonance: %d new match(es) for user %s", created, user_id)
    except Exception as e:
        logger.error("Resonance refresh failed for user %s: %s", user_id, e)
    finally:
        _resonance_running.discard(user_id)

async def sweep_deferred_pushes_forever(interval: int = 300) -> None:
    """Re-check quiet-hours deferrals forever, so they ring when they mature.

    ponytail: a plain in-process loop, so every uvicorn worker runs one (the
    unit file starts 2). Harmless — the rows are stamped as pushed, so the
    second worker finds nothing — but move it to the cron/admin-job pattern
    the weekly digest uses if the API is ever scaled past one box.
    """
    from app.services.notification_service import sweep_deferred_pushes

    while True:
        await asyncio.sleep(interval)
        try:
            async with async_session() as db:
                async with db.begin():
                    sent = await sweep_deferred_pushes(db)
            if sent:
                logger.info("Pushed %d notification(s) held by quiet hours", sent)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Deferred push sweep failed: %s", e)


async def run_weekly_digest_forever(interval: int = 900) -> None:
    """Send each reader's weekly digest at their own day and hour, checking every
    15 minutes. A digest missed while the server was off goes out when it's back,
    unless it would be more than 36 hours late (digest_service.LATE_LIMIT).

    Refuses to start while digest_copy still has unwritten text: a placeholder
    must never reach a reader.

    ponytail: one in-process loop per uvicorn worker, like the push sweeper. Each
    reader's week is claimed by a unique row before sending, so two workers never
    double-send. Move to a systemd timer if the API ever runs on more than one box.
    """
    from app.services.digest_service import missing_copy, run_due_digests

    missing = missing_copy()
    if missing:
        logger.error("Weekly digest NOT started: %d piece(s) of copy unwritten, e.g. %s",
                     len(missing), ", ".join(missing[:5]))
        return

    while True:
        await asyncio.sleep(interval)
        try:
            sent = await run_due_digests()
            if sent:
                logger.info("Weekly digest delivered to %d reader(s)", sent)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Weekly digest job failed: %s", e)


async def run_daily_facts_forever(interval: int = 900) -> None:
    """Send each reader's daily book fact at their own hour, checking every 15
    minutes. Only hand-checked bank facts and Wikipedia's own text ever go out
    (fact_service), so there is no copy gate to wait on.

    ponytail: in-process per worker, like the digest; the (user, day) unique row
    keeps two workers from double-sending.
    """
    from app.services.fact_service import run_due_facts

    while True:
        await asyncio.sleep(interval)
        try:
            sent = await run_due_facts()
            if sent:
                logger.info("Daily fact sent to %d reader(s)", sent)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Daily fact job failed: %s", e)


async def clean_expired_tokens_forever(interval: int = 6 * 3600, *, sleep=asyncio.sleep,
                                       now=lambda: datetime.now(timezone.utc)) -> None:
    """Delete expired refresh tokens every six hours (fix brief 2, #42). They only
    piled up until someone pressed the admin button. `sleep` and `now` are there
    so a test can run the schedule on a fake clock.

    ponytail: in-process per worker, like the loops above; a second worker's
    delete simply finds nothing.
    """
    while True:
        await sleep(interval)
        try:
            async with async_session() as db:
                async with db.begin():
                    deleted = await delete_expired_refresh_tokens(db, now())
                    # Usage events past 13 months go on the same schedule (handoff E).
                    old_events = await event_service.delete_old(db, now())
            if deleted:
                logger.info("Deleted %d expired refresh token(s)", deleted)
            if old_events:
                logger.info("Deleted %d usage event(s) past retention", old_events)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error("Expired token cleanup failed: %s", e)

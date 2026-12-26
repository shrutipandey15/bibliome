import logging
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.auth import get_current_user
from app.middleware.rate_limit import RateLimiter
from app.models.notification import TIER_SECURITY
from app.models.user import User
from app.schemas.echo import HandleChangeRequest
from app.schemas.user import (
    ACCOUNT_DELETE_CONFIRMATION,
    AccountDeleteRequest,
    PasswordChangeRequest,
    UserSettingsResponse,
    UserSettingsUpdate,
)
from app.services.auth_service import hash_password, revoke_all_refresh_tokens, verify_password
from app.services.export_service import build_export
from app.utils.redact import redact_email
from app.services.handle_service import HandleError, change_handle
from app.services.journal_service import (
    KeyBundleMissing,
    mark_password_wrap_stale,
    replace_key_bundle,
)
from app.services.notification_service import notify
from app.services.card_preview import ensure_preview
from app.services.dna_service import card_payload
from app.services.visibility import card_link, current_card_link, revoke_share_tokens
from app.utils.cookies import clear_refresh_cookie
from app.utils.emotions import canonicalize

logger = logging.getLogger("bibliome.user")
router = APIRouter(prefix="/user", tags=["user"])

# Per account, not per IP: an export walks the user's entire history in one
# request, and it's the same shape of work regardless of where it comes from.
export_limiter = RateLimiter(max_requests=5, window_seconds=3600, prefix="export")


def _settings_response(user: User) -> UserSettingsResponse:
    return UserSettingsResponse(
        display_name=user.display_name,
        profile_visibility=user.profile_visibility,
        is_public=user.is_public,
        personality_type=user.personality_type,
        reads_for=user.reads_for,
        card_show_season=user.card_show_season,
        card_show_red_flag=user.card_show_red_flag,
        feelings_public=user.feelings_public,
        username=user.username,
        handle=user.handle,
        email=user.email,
    )


@router.get("/settings", response_model=UserSettingsResponse)
async def get_settings(current_user: User = Depends(get_current_user)):
    """Get current user settings."""
    return _settings_response(current_user)


@router.patch("/settings", response_model=UserSettingsResponse)
async def update_settings(
    data: UserSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Update user settings (display name, profile visibility, stated preference)."""
    update_data = data.model_dump(exclude_unset=True)

    # Stated preference (B7.1) needs validation + it changes the contradiction
    # insight, so it dirties the DNA cache.
    if "reads_for" in update_data:
        raw = update_data.pop("reads_for")
        if raw is None or raw == []:
            current_user.reads_for = None
        else:
            canon = [canonicalize(s) for s in raw]
            if any(c is None for c in canon):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="reads_for must be 1–2 canonical emotion slugs.",
                )
            current_user.reads_for = canon
        current_user.dna_dirty = True

    # The switches are yes or no: an explicit null means "no change", never "unset".
    for key in ("card_show_season", "card_show_red_flag", "feelings_public"):
        if update_data.get(key, False) is None:
            update_data.pop(key)

    for field, value in update_data.items():
        if hasattr(current_user, field):
            setattr(current_user, field, value)

    # A switch changes what the link preview draws. Render the new one now, so
    # the next crawler to fetch the link never meets a missing image.
    if {"card_show_season", "card_show_red_flag"} & update_data.keys():
        await db.flush()
        if await current_card_link(db, current_user.id):
            card = card_payload(current_user)
            if card:
                await ensure_preview(db, current_user, card)

    await db.flush()
    return _settings_response(current_user)


@router.patch("/handle")
async def change_user_handle(
    data: HandleChangeRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Change the pseudonymous public handle (rate-limited; old handle enters a
    grace window before it can be reused)."""
    try:
        await change_handle(db, current_user, data.handle)
    except HandleError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return {"handle": current_user.handle}


@router.post("/change-password")
async def change_password(
    data: PasswordChangeRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Change password. Requires current password for verification.

    If the account has an encrypted journal, the password change also has to move
    its wrapped data key — which only the client can do. Send the re-wrapped
    bundle as ``journal_key_bundle`` and both are written in this one transaction,
    so there is never a moment where the stored wrap doesn't match the password.

    Omit it and the change still goes through; we then mark the password wrap
    stale and say so in the response rather than letting the user find out the
    next time they open their journal.
    """
    if not await verify_password(data.current_password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )

    current_user.password_hash = await hash_password(data.new_password)

    # Journal key, same transaction as the password itself.
    journal_state: dict | None = None
    if data.journal_key_bundle is not None:
        try:
            await replace_key_bundle(db, current_user.id, data.journal_key_bundle)
            journal_state = {"rewrapped": True}
        except KeyBundleMissing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "No journal key exists for this account, so there is nothing "
                    "to re-wrap. Set one up with POST /journal/key."
                ),
            )
    elif await mark_password_wrap_stale(db, current_user.id):
        journal_state = {
            "rewrapped": False,
            "locked": True,
            "recoverable_with_recovery_code": True,
            "message": (
                "Your journal is still encrypted under your old password. Unlock it "
                "with your recovery code, then re-wrap it (PUT /journal/key)."
            ),
        }

    # Changing the password revokes all sessions and clears this browser's cookie (P1-1).
    await revoke_all_refresh_tokens(db, current_user.id)
    await db.flush()
    clear_refresh_cookie(response)

    # Tier-0 security notice — always delivered, bypasses quiet hours/prefs.
    await notify(db, current_user.id, TIER_SECURITY, "password_changed",
                 payload={"message": "Your password was changed."})

    body: dict = {"message": "Password updated"}
    if journal_state is not None:
        body["journal"] = journal_state
    return body


@router.get("/export")
async def export_my_data(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Everything this account holds, as one JSON document (DPDP right of access).

    Served as a download rather than a plain body: the payload contains the whole
    shelf, the journal ciphertext and the wrapped key bundle, and it should land
    in a file rather than a browser tab or a proxy log.
    """
    await export_limiter.check_key(str(current_user.id))
    payload = await build_export(db, current_user)
    stamp = datetime.now().astimezone().strftime("%Y%m%d")
    return JSONResponse(
        content=jsonable_encoder(payload),
        headers={
            "Content-Disposition": f'attachment; filename="bibliome-export-{current_user.handle}-{stamp}.json"',
            # Never let an export sit in a shared cache.
            "Cache-Control": "no-store",
        },
    )


@router.post("/delete", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_account(
    data: AccountDeleteRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Erase this account and everything attached to it (DPDP right to erasure).

    Real erasure, not deactivation: every table referencing ``users.id`` carries
    ``ON DELETE CASCADE``, so entries, emotions, check-ins, collections, journal
    ciphertext, the key bundle, DNA snapshots, echoes, replies, reactions,
    blocks, mutes, reports, notifications, share tokens, refresh tokens and
    resonance matches/threads/messages all go with it. Nothing is left behind to
    re-identify, and the public aggregates are recomputed from what remains.

    POST rather than DELETE because it carries a body: the current password,
    required so a stolen access token alone can't destroy someone's library.

    Irreversible, and the encrypted journal is irreversible twice over — we have
    never held a key that could have read it, so there is nothing to restore
    from even in principle.
    """
    if not await verify_password(data.password, current_user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password is incorrect",
        )
    if data.confirm != ACCOUNT_DELETE_CONFIRMATION:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"To confirm, send confirm={ACCOUNT_DELETE_CONFIRMATION!r}.",
        )

    logger.info("Account deletion for user %s (%s)", current_user.id, redact_email(current_user.email))
    await db.delete(current_user)
    await db.flush()
    clear_refresh_cookie(response)


@router.get("/share-token")
async def get_share_token(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The reader's card link, or null if they have none. `off` says the reader
    turned it off, so the share sheet shows that instead of making a new one."""
    return {
        "share_token": await current_card_link(db, current_user.id),
        "off": current_user.card_link_off,
    }


@router.post("/share-token")
async def generate_share_token(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The reader's card link: one per reader, made once and reused, until
    "Turn off my card link" revokes it. The link preview image is rendered here,
    before anyone can paste the link anywhere, because WhatsApp caches a failed
    image fetch against the URL."""
    token = await card_link(db, current_user.id)
    # Asking for a link is the explicit "make a link" that ends "off".
    current_user.card_link_off = False
    card = card_payload(current_user)
    if card:
        await ensure_preview(db, current_user, card)
    await db.commit()
    return {"share_token": token}


@router.delete("/share-token", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_share_token(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """"Turn off my card link": revoke all of the reader's links, and remember
    it on the account so no device quietly makes a new one."""
    await revoke_share_tokens(db, current_user.id)
    current_user.card_link_off = True
    await db.flush()

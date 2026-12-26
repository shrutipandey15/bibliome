import re
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.middleware.auth import get_current_user
from app.middleware.rate_limit import RateLimiter
from app.models.notification import TIER_DIRECT
from app.models.book import Book
from app.models.collection import CollectionMessage, CollectionMessageReaction
from app.models.user import User
from app.services.collection_chat_service import (
    MESSAGE_PAGE_DEFAULT,
    MESSAGE_PAGE_MAX,
    ChatError,
    ChatRefused,
    annotate_messages,
    book_is_in_collection,
    conversation_sparks,
    get_pinned_message,
    list_conversations,
    list_messages,
    parse_mentions,
    set_pinned_message,
)
from app.services.collection_chat_service import delete_message as delete_chat_message
from app.services.collection_chat_service import notify_targets as chat_notify_targets
from app.services.collection_chat_service import post_message as post_chat_message
from app.services.collection_chat_service import set_reaction as set_chat_reaction
from app.utils.attachments import save_chat_image
from app.services.moderation import CRISIS_RESOURCES, VERDICT_CRISIS, submit_report
from app.services.notification_service import notify
from app.services.realtime_service import after_commit, publish_scope
from app.schemas.profile import (
    ChatReactionResponse,
    ChatReactionUpdate,
    CollectionBookAdd,
    CollectionConversation,
    CollectionCreate,
    CollectionInviteCreate,
    CollectionInvitePeek,
    CollectionInviteResponse,
    CollectionItemAdd,
    CollectionJoinResponse,
    CollectionMemberResponse,
    CollectionMessageCreate,
    CollectionMessageList,
    CollectionMessageResponse,
    CollectionReorder,
    CollectionReportRequest,
    CollectionResponse,
    CollectionUpdate,
    JoinedCollection,
    PinnedMessageResponse,
    PinRequest,
    ProfileUpdate,
    ReplyPreview,
)
from app.services.collection_service import (
    CollectionError,
    CollectionForbidden,
    add_book,
    add_item,
    create_collection,
    create_invite,
    delete_collection,
    ensure_owner_membership,
    get_owned_collection,
    get_visible_collection,
    list_joined_collections,
    list_members,
    peek_invite,
    redeem_invite,
    remove_book,
    remove_item,
    remove_member,
    reorder_items,
    revoke_invite,
    update_collection,
)
from app.services.handle_service import resolve_handle
from app.services.profile_service import compose_profile

router = APIRouter(tags=["profile"])

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def _sanitize_bio(text: str | None) -> str | None:
    if text is None:
        return None
    return _CONTROL_RE.sub("", text).strip() or None


# ── Profile ──

# The only User columns PATCH /me/profile may write. Keep in step with
# ProfileUpdate; anything absent here is ignored rather than rejected, so an
# older client sending a field we have since retired still succeeds.
ALLOWED_PROFILE_FIELDS = frozenset({"display_name", "bio", "profile_visibility"})


@router.get("/me/profile")
async def get_my_profile(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The self-view: full profile, editable client-side."""
    return await compose_profile(db, current_user.id, current_user)


@router.patch("/me/profile")
async def update_my_profile(
    data: ProfileUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    update = data.model_dump(exclude_unset=True)
    if "bio" in update:
        update["bio"] = _sanitize_bio(update["bio"])
    # setattr straight off the payload is only as safe as ProfileUpdate is
    # narrow, and that coupling is invisible from here: adding one field to the
    # schema — is_admin, email, password_hash — would silently make it writable
    # by anyone who can PATCH their own profile. The allowlist is spelled out at
    # the loop so the blast radius of a schema edit stays local to the schema.
    for field, value in update.items():
        if field not in ALLOWED_PROFILE_FIELDS:
            continue
        setattr(current_user, field, value)
    await db.flush()
    return await compose_profile(db, current_user.id, current_user)


@router.get("/profile/{handle}")
async def get_profile(
    handle: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Another reader's profile — visibility + block enforced server-side.
    Blocked or unknown → 404; private-to-stranger → minimal card."""
    owner, canonical = await resolve_handle(db, handle)
    if owner is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such profile")
    profile = await compose_profile(db, current_user.id, owner)
    if profile is None:  # blocked → appears not to exist
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No such profile")
    profile["canonical_handle"] = canonical  # supports "previously known as" redirect
    return profile


# ── Collections ──

@router.post("/collections", response_model=CollectionResponse, status_code=status.HTTP_201_CREATED)
async def post_collection(
    data: CollectionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        c = await create_collection(db, current_user.id, data.title, data.description, data.visibility)
    except CollectionError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return CollectionResponse(id=c.id, title=c.title, description=c.description, visibility=c.visibility, position=c.position)


async def _owned_or_404(db: AsyncSession, collection_id: uuid.UUID, user_id: uuid.UUID):
    c = await get_owned_collection(db, collection_id, user_id)
    if c is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found")
    return c


@router.patch("/collections/{collection_id}", response_model=CollectionResponse)
async def patch_collection(
    collection_id: uuid.UUID,
    data: CollectionUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    c = await _owned_or_404(db, collection_id, current_user.id)
    try:
        await update_collection(db, c, **data.model_dump(exclude_unset=True))
    except CollectionError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return CollectionResponse(id=c.id, title=c.title, description=c.description, visibility=c.visibility, position=c.position)


@router.delete("/collections/{collection_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_collection_endpoint(
    collection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    c = await _owned_or_404(db, collection_id, current_user.id)
    # Read who's in it BEFORE deleting — the membership rows cascade away with
    # the collection, and every other member is about to lose this room and
    # its whole history with no warning otherwise.
    other_members = [m.user_id for m in await list_members(db, c.id) if m.user_id != current_user.id]
    title = c.title
    await delete_collection(db, c)
    for uid in other_members:
        await notify(
            db, uid, TIER_DIRECT, "collection_deleted",
            {"title": title}, actor_id=current_user.id,
        )


@router.post("/collections/{collection_id}/items", status_code=status.HTTP_204_NO_CONTENT)
async def add_collection_item(
    collection_id: uuid.UUID,
    data: CollectionItemAdd,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    c = await _owned_or_404(db, collection_id, current_user.id)
    try:
        await add_item(db, c, data.entry_id, current_user.id)
    except CollectionError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.delete("/collections/{collection_id}/items/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_collection_item(
    collection_id: uuid.UUID,
    entry_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    c = await _owned_or_404(db, collection_id, current_user.id)
    await remove_item(db, c, entry_id)


@router.patch("/collections/{collection_id}/reorder", status_code=status.HTTP_204_NO_CONTENT)
async def reorder_collection(
    collection_id: uuid.UUID,
    data: CollectionReorder,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    c = await _owned_or_404(db, collection_id, current_user.id)
    await reorder_items(db, c, data.entry_ids)


# ── Shared collections (#5) ──
#
# Owner-only routes keep using `_owned_or_404`. Anything a member can reach goes
# through `_visible_or_404`, so membership is the single gate.

async def _visible_or_404(db: AsyncSession, collection_id: uuid.UUID, user_id: uuid.UUID):
    c, member = await get_visible_collection(db, collection_id, user_id)
    if c is None:
        # 404, not 403: a non-member must not be able to probe which collection
        # ids exist.
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Collection not found")
    return c, member


@router.get("/collections/joined", response_model=list[JoinedCollection])
async def get_joined_collections(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Collections this reader joined but does not own.

    Declared BEFORE `/collections/{collection_id}` routes so "joined" is not
    swallowed as a collection id.
    """
    return [JoinedCollection(**row) for row in await list_joined_collections(db, current_user.id)]


@router.post(
    "/collections/{collection_id}/invites",
    response_model=CollectionInviteResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_collection_invite(
    collection_id: uuid.UUID,
    data: CollectionInviteCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Mint an invite link. Owner only.

    The raw token is in this response and nowhere else — only its hash is stored,
    so it can never be read back. Losing it means minting another.
    """
    c = await _owned_or_404(db, collection_id, current_user.id)
    await ensure_owner_membership(db, c)
    try:
        invite, raw = await create_invite(
            db, c, current_user.id,
            expires_at=data.expires_at, max_uses=data.max_uses,
        )
    except CollectionError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    return CollectionInviteResponse(
        id=invite.id,
        token=raw,
        expires_at=invite.expires_at,
        max_uses=invite.max_uses,
    )


@router.delete(
    "/collections/{collection_id}/invites/{invite_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def revoke_collection_invite(
    collection_id: uuid.UUID,
    invite_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Kill a link. Already-joined members stay — revoking is about the door, not
    the people who came through it."""
    c = await _owned_or_404(db, collection_id, current_user.id)
    await revoke_invite(db, c, invite_id)


@router.get("/collections/invites/{token}", response_model=CollectionInvitePeek)
async def peek_collection_invite(
    token: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """What this link points at, without joining — so the join screen can name
    the collection instead of asking someone to accept a blind invitation."""
    c = await peek_invite(db, token)
    if c is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This invite has expired or been revoked",
        )
    members = await list_members(db, c.id)
    return CollectionInvitePeek(
        collection_id=c.id,
        title=c.title,
        description=c.description,
        member_count=len(members),
        book_count=len(c.items),
        already_member=any(m.user_id == current_user.id for m in members),
    )


@router.post("/collections/invites/{token}/join", response_model=CollectionJoinResponse)
async def join_collection(
    token: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Join by link. Clicking twice is not an error — it reports joined:false."""
    c, joined = await redeem_invite(db, token, current_user.id)
    if c is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="This invite has expired or been revoked",
        )

    if joined:
        # Only a genuine new join — clicking an already-redeemed link again
        # must stay silent, or reopening the invite link would re-notify the
        # whole room every time. `chat_notify_targets` already computes
        # "current members minus the actor minus anyone blocked", the same
        # fan-out a new message uses, and the join has already been
        # committed by `redeem_invite` so the new member is correctly
        # excluded rather than notifying themselves.
        for uid in await chat_notify_targets(db, c.id, current_user.id):
            await notify(
                db, uid, TIER_DIRECT, "collection_joined",
                {"collection_id": str(c.id), "actors": [current_user.handle], "count": 1},
                batch_key=f"collection_joined:{c.id}:{uid}",
                actor_id=current_user.id,
            )

    return CollectionJoinResponse(collection_id=c.id, title=c.title, joined=joined)


@router.get(
    "/collections/{collection_id}/members",
    response_model=list[CollectionMemberResponse],
)
async def get_collection_members(
    collection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Who is in here. Members only — the list is not public."""
    await _visible_or_404(db, collection_id, current_user.id)
    return [
        CollectionMemberResponse(
            user_id=m.user_id,
            handle=getattr(m.user, "handle", None),
            role=m.role,
            joined_at=m.joined_at,
        )
        for m in await list_members(db, collection_id)
    ]


@router.delete(
    "/collections/{collection_id}/members/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_collection_member(
    collection_id: uuid.UUID,
    user_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Remove a member, or leave yourself. The owner can do the former; anyone
    can do the latter to themselves. The owner cannot leave their own collection.
    """
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    if user_id != current_user.id and current_user.id != c.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the owner can remove other members",
        )
    try:
        await remove_member(db, c, user_id)
    except CollectionForbidden as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))


@router.post("/collections/{collection_id}/books", status_code=status.HTTP_204_NO_CONTENT)
async def add_collection_book(
    collection_id: uuid.UUID,
    data: CollectionBookAdd,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Add a book by canonical id. Any member may add."""
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    try:
        await add_book(db, c, data.book_id, current_user.id)
    except CollectionError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.delete(
    "/collections/{collection_id}/books/{book_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_collection_book(
    collection_id: uuid.UUID,
    book_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Remove a book. Members may remove only what they added; the owner, any."""
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    try:
        await remove_book(db, c, book_id, current_user.id)
    except CollectionForbidden as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))


# ── Collection chat (#6) ──
#
# Routed under the collection and anchored to a book. There is deliberately no
# "general" room: a collection is a set of books, and a general channel would
# turn it into a group chat that happens to have books in it.

chat_limiter = RateLimiter(max_requests=120, window_seconds=3600, prefix="collection_msg")


@router.get(
    "/collections/{collection_id}/conversations",
    response_model=list[CollectionConversation],
)
async def get_collection_conversations(
    collection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Every book in the collection, with when it was last spoken about.

    Books with nothing said yet are included — this shows where a conversation
    *could* start, not only where one already has.
    """
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    return [CollectionConversation(**row) for row in await list_conversations(db, c, current_user.id)]


@router.get(
    "/collections/{collection_id}/messages",
    response_model=CollectionMessageList,
)
async def get_collection_messages(
    collection_id: uuid.UUID,
    book_id: uuid.UUID | None = Query(default=None, description="Only messages attached to this book"),
    before: datetime | None = Query(default=None, description="Page backward from this timestamp"),
    before_id: uuid.UUID | None = Query(default=None, description="Tie-breaker for `before`"),
    after: datetime | None = Query(default=None, description="Only what arrived after this — the live poll"),
    limit: int = Query(default=MESSAGE_PAGE_DEFAULT, ge=1, le=MESSAGE_PAGE_MAX),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The collection's room, oldest-first.

    One room, not one per book: `book_id` narrows the same room rather than
    opening a different one. `after` is the live poll — it returns only what has
    arrived since, so a quiet room is nearly free to watch.
    """
    c, _ = await _visible_or_404(db, collection_id, current_user.id)

    messages = await list_messages(
        db, c.id, current_user.id, book_id=book_id,
        limit=limit, before=before, before_id=before_id, after=after,
    )

    sender_ids = {m.sender_id for m in messages}
    handles = dict((await db.execute(
        select(User.id, User.handle).where(User.id.in_(sender_ids))
    )).all()) if sender_ids else {}

    # Titles for attached books, so a message can render its label without the
    # client holding the whole shelf.
    book_ids = {m.book_id for m in messages if m.book_id}
    titles = dict((await db.execute(
        select(Book.id, Book.title).where(Book.id.in_(book_ids))
    )).all()) if book_ids else {}

    counts, mine, previews = await annotate_messages(db, messages, current_user.id)

    return CollectionMessageList(
        messages=[
            CollectionMessageResponse(
                id=m.id,
                book_id=m.book_id,
                book_title=titles.get(m.book_id),
                handle=handles.get(m.sender_id),
                is_mine=m.sender_id == current_user.id,
                body=m.body,
                created_at=m.created_at,
                reply_to=ReplyPreview(**previews[m.id]) if m.id in previews else None,
                reaction_counts=counts.get(m.id, {}),
                my_reactions=mine.get(m.id, []),
                attachment_url=(
                    f"/collections/{collection_id}/messages/{m.id}/attachment" if m.attachment_path else None
                ),
            )
            for m in messages
        ],
        # A backward page is only offered when it came back full; a poll never
        # offers one, because it is reading the newest end.
        next_before=messages[0].created_at if (after is None and len(messages) == limit) else None,
        next_before_id=messages[0].id if (after is None and len(messages) == limit) else None,
    )


@router.post(
    "/collections/{collection_id}/messages",
    response_model=CollectionMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_collection_message(
    collection_id: uuid.UUID,
    data: CollectionMessageCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Say something in the collection. Any member may. A book may be attached."""
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    await chat_limiter.check_key(str(current_user.id))

    try:
        message, verdict = await post_chat_message(
            db, c, current_user.id, data.body, book_id=data.book_id, reply_to_id=data.reply_to_id,
        )
    except ChatRefused as e:
        # 422, not 400: the request was well-formed, the content is what was
        # refused. The sender is told plainly rather than left to wonder.
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except ChatError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    title = None
    if message.book_id:
        title = (await db.execute(
            select(Book.title).where(Book.id == message.book_id)
        )).scalar_one_or_none()

    reply_to = None
    if message.reply_to_id:
        quoted = (await db.execute(
            select(CollectionMessage.body, User.handle)
            .join(User, User.id == CollectionMessage.sender_id)
            .where(CollectionMessage.id == message.reply_to_id)
        )).first()
        if quoted:
            reply_to = ReplyPreview(id=message.reply_to_id, handle=quoted.handle, body=quoted.body)

    for uid in await chat_notify_targets(db, c.id, current_user.id):
        await notify(
            db, uid, TIER_DIRECT, "collection_message",
            {"collection_id": str(c.id), "book_id": str(book_id) if (book_id := message.book_id) else None},
            batch_key=f"collection_message:{c.id}",
            actor_id=current_user.id,
        )

    # A mention is a separate, stronger signal than "the room said something" —
    # its own notification kind and its own per-recipient batch key, so a burst
    # of mentions across several messages coalesces without merging into the
    # generic room activity above.
    mentioned = parse_mentions(message.body, await list_members(db, c.id))
    mentioned.discard(current_user.id)
    for uid in mentioned:
        await notify(
            db, uid, TIER_DIRECT, "chat_mention",
            {"collection_id": str(c.id), "message_id": str(message.id), "actors": [current_user.handle], "count": 1},
            batch_key=f"chat_mention:{c.id}:{uid}",
            actor_id=current_user.id,
        )

    return CollectionMessageResponse(
        id=message.id,
        book_id=message.book_id,
        book_title=title,
        handle=current_user.handle,
        is_mine=True,
        body=message.body,
        created_at=message.created_at,
        crisis=dict(CRISIS_RESOURCES) if verdict == VERDICT_CRISIS else None,
        reply_to=reply_to,
    )


@router.post(
    "/collections/{collection_id}/messages/image",
    response_model=CollectionMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_collection_image_message(
    collection_id: uuid.UUID,
    request: Request,
    body: str = Form(...),
    book_id: uuid.UUID | None = Form(default=None),
    reply_to_id: uuid.UUID | None = Form(default=None),
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Say something with a photo attached — a page, a margin note, a shelf.
    A separate multipart endpoint, same reasoning as the resonance one: it
    doesn't change the JSON contract every existing caller of the plain
    `/messages` endpoint already depends on."""
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    await chat_limiter.check_key(str(current_user.id))

    path, content_type = await save_chat_image(file)
    try:
        message, verdict = await post_chat_message(
            db, c, current_user.id, body, book_id=book_id, reply_to_id=reply_to_id,
            attachment_path=path, attachment_type=content_type,
        )
    except ChatRefused as e:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(e))
    except ChatError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    title = None
    if message.book_id:
        title = (await db.execute(
            select(Book.title).where(Book.id == message.book_id)
        )).scalar_one_or_none()

    reply_to = None
    if message.reply_to_id:
        quoted = (await db.execute(
            select(CollectionMessage.body, User.handle)
            .join(User, User.id == CollectionMessage.sender_id)
            .where(CollectionMessage.id == message.reply_to_id)
        )).first()
        if quoted:
            reply_to = ReplyPreview(id=message.reply_to_id, handle=quoted.handle, body=quoted.body)

    for uid in await chat_notify_targets(db, c.id, current_user.id):
        await notify(
            db, uid, TIER_DIRECT, "collection_message",
            {"collection_id": str(c.id), "book_id": str(message.book_id) if message.book_id else None},
            batch_key=f"collection_message:{c.id}",
            actor_id=current_user.id,
        )

    mentioned = parse_mentions(message.body, await list_members(db, c.id))
    mentioned.discard(current_user.id)
    for uid in mentioned:
        await notify(
            db, uid, TIER_DIRECT, "chat_mention",
            {"collection_id": str(c.id), "message_id": str(message.id), "actors": [current_user.handle], "count": 1},
            batch_key=f"chat_mention:{c.id}:{uid}",
            actor_id=current_user.id,
        )

    return CollectionMessageResponse(
        id=message.id,
        book_id=message.book_id,
        book_title=title,
        handle=current_user.handle,
        is_mine=True,
        body=message.body,
        created_at=message.created_at,
        crisis=dict(CRISIS_RESOURCES) if verdict == VERDICT_CRISIS else None,
        reply_to=reply_to,
        attachment_url=f"/collections/{collection_id}/messages/{message.id}/attachment",
    )


@router.get("/collections/{collection_id}/messages/{message_id}/attachment")
async def get_collection_message_attachment(
    collection_id: uuid.UUID,
    message_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The photo attached to one message. Members only, same 404-not-403 rule
    as the rest of this room — the file itself never sits behind a public or
    guessable static URL."""
    await _visible_or_404(db, collection_id, current_user.id)
    row = (await db.execute(
        select(CollectionMessage.attachment_path, CollectionMessage.attachment_type).where(
            CollectionMessage.id == message_id, CollectionMessage.collection_id == collection_id,
        )
    )).first()
    path, content_type = row or (None, None)
    if not path:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No attachment here")
    return FileResponse(path, media_type=content_type or "application/octet-stream")


@router.get("/collections/{collection_id}/sparks")
async def get_collection_sparks(
    collection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Something to say when nobody knows how to start.

    Facts are counted from this collection and checkable by anyone in it;
    questions are plainly questions. Nothing invented — the rest of the product
    refuses to fabricate claims about books and this is not the exception.
    """
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    return {"sparks": await conversation_sparks(db, c, current_user.id)}


@router.get(
    "/collections/{collection_id}/pinned",
    response_model=PinnedMessageResponse,
)
async def get_collection_pinned(
    collection_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """The one message currently pinned above the room, if any."""
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    pinned = await get_pinned_message(db, c)
    return PinnedMessageResponse(pinned=ReplyPreview(**pinned) if pinned else None)


@router.put(
    "/collections/{collection_id}/pinned",
    response_model=PinnedMessageResponse,
)
async def put_collection_pinned(
    collection_id: uuid.UUID,
    data: PinRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Pin a message (replacing whatever was pinned), or clear it with a null
    `message_id`. Any member may — see the service docstring for why."""
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    try:
        await set_pinned_message(db, c, data.message_id, current_user.id)
    except ChatError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    pinned = await get_pinned_message(db, c)
    # A live nudge, not a notification — pinning is a quiet utility with no
    # business ringing anyone's bell, so this rides the same scope channel as
    # presence/typing (publish_scope) rather than notify(), which always
    # persists a Notification row. Without this, another open tab only picks
    # up a pin change on its next poll (~20s) or a reload.
    #
    # The "scope" field is load-bearing, not decoration: app/routers/realtime.py
    # only forwards a pattern-subscribed rt:scope:* message to sockets that have
    # actually entered that scope IF the event carries one — an event with no
    # "scope" key skips that check entirely and reaches every connected socket.
    # presence/typing already set it for the same reason; this must too.
    scope = f"collection:{collection_id}"
    after_commit(db, publish_scope, scope, {"type": "notify", "kind": "collection_pinned", "scope": scope})
    return PinnedMessageResponse(pinned=ReplyPreview(**pinned) if pinned else None)


@router.delete(
    "/collections/{collection_id}/messages/{message_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_collection_message(
    collection_id: uuid.UUID,
    message_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Delete a message. Authors may delete their own; the owner, any."""
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    try:
        deleted = await delete_chat_message(db, c, message_id, current_user.id)
    except PermissionError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))
    if deleted:
        # Take it off every open screen, not just the deleter's. "scope" is
        # required: see put_collection_pinned.
        scope = f"collection:{collection_id}"
        after_commit(db, publish_scope, scope, {
            "type": "notify", "kind": "chat_message_deleted", "scope": scope, "message_id": str(message_id),
        })


@router.post(
    "/collections/{collection_id}/messages/{message_id}/react",
    response_model=ChatReactionResponse,
)
async def react_to_collection_message(
    collection_id: uuid.UUID,
    message_id: uuid.UUID,
    data: ChatReactionUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Set/unset a reaction. Public within the room — any member sees any
    member's reactions on any message, unlike Echo's author-only tally."""
    await _visible_or_404(db, collection_id, current_user.id)
    sender_id = (await db.execute(
        select(CollectionMessage.sender_id).where(
            CollectionMessage.id == message_id, CollectionMessage.collection_id == collection_id,
        )
    )).scalar_one_or_none()
    if sender_id is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Message not found")

    try:
        await set_chat_reaction(db, message_id, current_user.id, data.kind, data.on)
    except ChatError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    # Only on adding a reaction, and only to the message's own author — a
    # removal is not news, and notify() already drops the self-reaction case.
    if data.on:
        await notify(
            db, sender_id, TIER_DIRECT, "chat_reaction",
            {"collection_id": str(collection_id), "message_id": str(message_id), "kind": data.kind, "actors": [current_user.handle], "count": 1},
            batch_key=f"chat_reaction:{message_id}",
            actor_id=current_user.id,
        )

    rows = (await db.execute(
        select(CollectionMessageReaction.kind, CollectionMessageReaction.user_id)
        .where(CollectionMessageReaction.message_id == message_id)
    )).all()
    counts: dict[str, int] = {}
    my_kinds: list[str] = []
    for kind, uid in rows:
        counts[kind] = counts.get(kind, 0) + 1
        if uid == current_user.id:
            my_kinds.append(kind)

    # Adding or removing, everyone with the conversation open sees the new tally.
    # The counts travel with it: the message may be older than a refetch covers.
    scope = f"collection:{collection_id}"
    after_commit(db, publish_scope, scope, {
        "type": "notify", "kind": "chat_reactions", "scope": scope,
        "message_id": str(message_id), "reaction_counts": counts,
    })

    return ChatReactionResponse(my_reactions=my_kinds, reaction_counts=counts)


@router.post(
    "/collections/{collection_id}/report",
    status_code=status.HTTP_202_ACCEPTED,
)
async def report_collection_conversation(
    collection_id: uuid.UUID,
    data: CollectionReportRequest = CollectionReportRequest(),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Report a conversation to moderation.

    The whole conversation is the target, not a single message — the same call
    thread reporting makes, and for the same reason: what is wrong is usually a
    pattern rather than one line. Reporting does NOT auto-hide the room: a
    private group must not be silenceable on one member's say-so. Blocking is the
    remedy the reporter holds themselves.
    """
    c, _ = await _visible_or_404(db, collection_id, current_user.id)
    # "collection_conversation" overflows the reports.target_type varchar(20).
    await submit_report(db, current_user.id, "collection_chat", c.id, data.category)
    return {"status": "received"}

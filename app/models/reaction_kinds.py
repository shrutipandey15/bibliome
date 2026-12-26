"""The reactions for chat surfaces (collection rooms, resonance threads), shared
so the two never drift apart. Echo has its own (`app/models/echo.py`).

Six everyday meanings, which the frontend draws in the app's own ink. A reader
has at most one on a message. They replaced seven literary marks (2026-12) that
nobody could tell apart; rows given with those are kept as stored and read as
the nearest of the six, so nothing here needs a data migration.
"""
from typing import Annotated, Literal

from pydantic import BeforeValidator
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert

CHAT_REACTION_KINDS = ("love", "funny", "crying", "whoa", "yes", "exactly")

FORMER_KINDS = {
    "resonated": "exactly",
    "noted": "yes",
    "reconsidered": "love",
    "warm": "love",
    "underlined": "love",
    "quotable": "love",
    "chills": "whoa",
}


def current_kind(kind):
    return FORMER_KINDS.get(kind, kind) if isinstance(kind, str) else kind


# What the API accepts. A former name still works, for an app not yet refreshed.
ChatReactionKind = Annotated[
    Literal["love", "funny", "crying", "whoa", "yes", "exactly"], BeforeValidator(current_kind),
]


async def set_message_reaction(db, model, message_id, user_id, kind: str, on: bool) -> None:
    """Give a reaction, in place of any the reader had here, or take it back."""
    own = (model.message_id == message_id, model.user_id == user_id)
    if on:
        await db.execute(delete(model).where(*own, model.kind != kind))
        await db.execute(insert(model).values(
            message_id=message_id, user_id=user_id, kind=kind,
        ).on_conflict_do_nothing())
    else:
        stored = [kind, *(old for old, new in FORMER_KINDS.items() if new == kind)]
        await db.execute(delete(model).where(*own, model.kind.in_(stored)))
    await db.flush()


async def tally_reactions(db, model, message_ids, viewer_id) -> tuple[dict, dict]:
    """({message_id: {kind: readers}}, {message_id: [the viewer's own kinds]})."""
    rows = (await db.execute(
        select(model.message_id, model.kind, model.user_id).where(model.message_id.in_(message_ids))
        .order_by(model.created_at, model.id)
    )).all()
    counts: dict = {}
    mine: dict = {}
    # Two former marks from one reader can now mean the same thing: count it once.
    for mid, kind, uid in dict.fromkeys((mid, current_kind(kind), uid) for mid, kind, uid in rows):
        tally = counts.setdefault(mid, {})
        tally[kind] = tally.get(kind, 0) + 1
        if uid == viewer_id:
            mine.setdefault(mid, []).append(kind)
    return counts, mine

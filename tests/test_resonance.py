"""Resonance matching + connection tests.

The GATE properties, in order of how much damage their failure does:
  1. Identity never leaves the API before both sides accept.
  2. A sealed note is unreadable to the person it was sent to until they answer.
  3. Nothing anywhere is counted in public.
  4. Matching is batch-computed, not derived on read.
"""

import uuid

import pytest

pytestmark = pytest.mark.asyncio

PASSWORD = "hunter2pass"


async def _user(client, name):
    await client.post("/api/auth/register", json={
        "email": f"{name}@example.com", "username": name, "password": PASSWORD,
    })
    r = await client.post("/api/auth/login", json={"email": f"{name}@example.com", "password": PASSWORD})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _log_book(client, headers, title="Piranesi", emotions=None, status="finished"):
    """Log an engaged entry with emotions — the raw material resonance runs on."""
    body = {
        "title": title,
        "author": "Susanna Clarke",
        "status": status,
        "intensity": 8,
        "emotions": emotions or [{"emotion_id": "awe", "strength": 8}],
    }
    r = await client.post("/api/entries", json=body, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()


async def _refresh(user_id):
    """Run the batch job the way production does — out of band, own session."""
    from app.database import async_session
    from app.services.resonance_service import refresh_matches_for_user

    async with async_session() as db:
        async with db.begin():
            return await refresh_matches_for_user(db, uuid.UUID(user_id))


async def _me(client, headers):
    r = await client.get("/api/auth/me", headers=headers)
    return r.json()


async def _pair(client, a_emotions=None, b_emotions=None, title="Piranesi", names=("ann", "bea")):
    """Two readers on the same book with overlapping emotions, matched."""
    ha = await _user(client, names[0])
    hb = await _user(client, names[1])
    await _log_book(client, ha, title, a_emotions or [{"emotion_id": "awe", "strength": 8}])
    await _log_book(client, hb, title, b_emotions or [{"emotion_id": "awe", "strength": 7}])
    me_a = await _me(client, ha)
    await _refresh(me_a["id"])
    return ha, hb


# ── Matching ──

async def test_shared_emotion_on_same_book_produces_a_match(client):
    ha, hb = await _pair(client)

    r = await client.get("/api/resonance/matches", headers=ha)
    assert r.status_code == 200, r.text
    matches = r.json()["matches"]
    assert len(matches) == 1
    assert matches[0]["book_title"] == "Piranesi"
    assert [s["emotion_id"] for s in matches[0]["shared_emotions"]] == ["awe"]

    # The pair row serves both readers — B sees the same match, not a second one.
    r = await client.get("/api/resonance/matches", headers=hb)
    assert len(r.json()["matches"]) == 1


async def test_new_match_notifies_the_reader_who_was_already_there(client):
    ha = await _user(client, "gia")
    hb = await _user(client, "hal")
    await _log_book(client, ha, "Piranesi", [{"emotion_id": "awe", "strength": 8}])
    await _log_book(client, hb, "Piranesi", [{"emotion_id": "awe", "strength": 7}])
    await _refresh((await _me(client, hb))["id"])

    kinds = lambda h: client.get("/api/notifications", headers=h)
    a = [n for n in (await kinds(ha)).json()["notifications"] if n["kind"] == "resonance_match"]
    assert len(a) == 1
    assert a[0]["payload"].get("book_title") is None  # contentless, like every resonance notice
    b = [n for n in (await kinds(hb)).json()["notifications"] if n["kind"] == "resonance_match"]
    assert b == []  # the reader whose entry made the match isn't pinged about it


async def test_same_book_no_shared_emotion_is_not_a_match(client):
    ha = await _user(client, "cara")
    hb = await _user(client, "dee")
    await _log_book(client, ha, "Piranesi", [{"emotion_id": "awe", "strength": 8}])
    await _log_book(client, hb, "Piranesi", [{"emotion_id": "amusement", "strength": 8}])
    await _refresh((await _me(client, ha))["id"])

    r = await client.get("/api/resonance/matches", headers=ha)
    assert r.json()["matches"] == []


async def test_shared_emotion_different_book_is_not_a_match(client):
    ha = await _user(client, "eve")
    hb = await _user(client, "fay")
    await _log_book(client, ha, "Piranesi", [{"emotion_id": "awe", "strength": 8}])
    await _log_book(client, hb, "Beloved", [{"emotion_id": "awe", "strength": 8}])
    await _refresh((await _me(client, ha))["id"])

    r = await client.get("/api/resonance/matches", headers=ha)
    assert r.json()["matches"] == []


async def test_similar_intensity_is_strong_far_intensity_is_light(client):
    ha, _ = await _pair(
        client,
        a_emotions=[{"emotion_id": "awe", "strength": 9}],
        b_emotions=[{"emotion_id": "awe", "strength": 8}],
        names=("gia", "hal"),
    )
    r = await client.get("/api/resonance/matches", headers=ha)
    match = r.json()["matches"][0]
    assert match["strength"] == "strong"
    assert match["shared_emotions"][0]["close"] is True

    ha2, _ = await _pair(
        client,
        a_emotions=[{"emotion_id": "grief", "strength": 10}],
        b_emotions=[{"emotion_id": "grief", "strength": 2}],
        title="Beloved",
        names=("iris", "jodi"),
    )
    r = await client.get("/api/resonance/matches", headers=ha2)
    match = r.json()["matches"][0]
    assert match["strength"] == "light"
    assert match["shared_emotions"][0]["close"] is False


async def test_at_most_three_matches_are_surfaced(client):
    """Calm, not a flood: five overlapping readers still yield three suggestions."""
    ha = await _user(client, "kay")
    titles = ["Piranesi", "Beloved", "Dune", "Stoner", "Ubik"]
    for t in titles:
        await _log_book(client, ha, t, [{"emotion_id": "awe", "strength": 8}])
    for i, t in enumerate(titles):
        h = await _user(client, f"peer{i}")
        await _log_book(client, h, t, [{"emotion_id": "awe", "strength": 8}])

    await _refresh((await _me(client, ha))["id"])
    r = await client.get("/api/resonance/matches", headers=ha)
    assert len(r.json()["matches"]) == 3


async def test_surfaced_set_is_stable_across_loads(client):
    """The three suggestions a reader saw yesterday are the three they see today
    — the set doesn't reshuffle under them as new candidates arrive."""
    ha = await _user(client, "lena")
    titles = ["Piranesi", "Beloved", "Dune", "Stoner"]
    for t in titles:
        await _log_book(client, ha, t, [{"emotion_id": "awe", "strength": 8}])
    for i, t in enumerate(titles):
        h = await _user(client, f"stable{i}")
        await _log_book(client, h, t, [{"emotion_id": "awe", "strength": 8}])
    await _refresh((await _me(client, ha))["id"])

    first = {m["match_id"] for m in (await client.get("/api/resonance/matches", headers=ha)).json()["matches"]}
    second = {m["match_id"] for m in (await client.get("/api/resonance/matches", headers=ha)).json()["matches"]}
    assert first == second


async def test_blocked_users_are_never_matched(client):
    ha = await _user(client, "mia")
    hb = await _user(client, "ned")
    await _log_book(client, ha, "Piranesi", [{"emotion_id": "awe", "strength": 8}])
    await _log_book(client, hb, "Piranesi", [{"emotion_id": "awe", "strength": 8}])

    ned = await _me(client, hb)
    await client.post("/api/social/blocks", json={"handle": ned.get("handle") or ned["username"]}, headers=ha)

    await _refresh((await _me(client, ha))["id"])
    assert (await client.get("/api/resonance/matches", headers=ha)).json()["matches"] == []


async def test_refresh_is_idempotent(client):
    ha, _ = await _pair(client, names=("oda", "pia"))
    me = await _me(client, ha)
    assert await _refresh(me["id"]) == 0  # already banked by _pair; nothing new
    assert len((await client.get("/api/resonance/matches", headers=ha)).json()["matches"]) == 1


# ── Privacy ──

async def test_suggestion_carries_no_identity(client):
    ha, _ = await _pair(client, names=("quin", "rae"))
    match = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]

    assert match["handle"] is None
    for key in match:
        assert not any(bad in key.lower() for bad in ("user_id", "email", "name", "username")) or key in (
            "book_title", "book_author",
        )
    # And nothing in the serialized payload resolves to the other reader.
    assert "rae" not in str(match).lower()


async def test_a_sealed_note_is_unreadable_until_the_recipient_answers(client):
    ha, hb = await _pair(client, names=("sam", "tia"))
    match_id = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]["match_id"]

    r = await client.post(
        f"/api/resonance/{match_id}/reach",
        json={"note": "The house. I have not stopped thinking about the house."},
        headers=ha,
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "pending"
    assert r.json()["direction"] == "you_reached"

    # The recipient sees that someone reached — and not one word of what they said.
    theirs = (await client.get("/api/resonance/matches", headers=hb)).json()["matches"][0]
    assert theirs["status"] == "pending"
    assert theirs["direction"] == "they_reached"
    assert theirs["their_note"] is None
    assert theirs["handle"] is None
    assert "house" not in str(theirs).lower()


async def test_identity_and_note_appear_only_after_both_accept(client):
    ha, hb = await _pair(client, names=("uma", "vic"))
    match_id = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]["match_id"]
    await client.post(f"/api/resonance/{match_id}/reach", json={"note": "the house"}, headers=ha)

    r = await client.post(f"/api/resonance/{match_id}/respond", json={"accept": True}, headers=hb)
    assert r.status_code == 200, r.text
    connected = r.json()
    assert connected["status"] == "connected"
    assert connected["handle"] == "uma"          # now, and not before
    assert connected["their_note"] == "the house"
    assert connected["thread_id"] is not None

    mine = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]
    assert mine["handle"] == "vic"


async def test_a_non_party_cannot_touch_a_match(client):
    ha, _ = await _pair(client, names=("wren", "xen"))
    match_id = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]["match_id"]
    outsider = await _user(client, "snoop")

    # 404, not 403: a 403 would confirm the match exists.
    r = await client.post(f"/api/resonance/{match_id}/reach", json={"note": "hi"}, headers=outsider)
    assert r.status_code == 404
    r = await client.post(f"/api/resonance/{match_id}/respond", json={"accept": True}, headers=outsider)
    assert r.status_code == 404


async def test_no_public_counts_anywhere(client):
    ha, _ = await _pair(client, names=("yuri", "zoe"))
    payload = (await client.get("/api/resonance/matches", headers=ha)).json()

    # The only number is the reader's own remaining reach budget.
    assert set(payload.keys()) == {"matches", "reaches_left_today"}
    for key in payload["matches"][0]:
        assert not any(bad in key.lower() for bad in ("count", "total", "followers", "popular"))


# ── Declines ──

async def test_decline_closes_the_match_permanently(client):
    ha, hb = await _pair(client, names=("abe", "bre"))
    match_id = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]["match_id"]
    await client.post(f"/api/resonance/{match_id}/reach", json={"note": "hello"}, headers=ha)

    r = await client.post(f"/api/resonance/{match_id}/respond", json={"accept": False}, headers=hb)
    assert r.json()["status"] == "declined"

    # Gone for both sides, and never re-suggested by a later batch run.
    assert (await client.get("/api/resonance/matches", headers=ha)).json()["matches"] == []
    assert (await client.get("/api/resonance/matches", headers=hb)).json()["matches"] == []
    await _refresh((await _me(client, ha))["id"])
    assert (await client.get("/api/resonance/matches", headers=ha)).json()["matches"] == []


async def test_declined_pair_is_not_rematched_on_another_book(client):
    """A no is about the person, not the title."""
    ha = await _user(client, "cyd")
    hb = await _user(client, "dov")
    for t in ("Piranesi", "Beloved"):
        await _log_book(client, ha, t, [{"emotion_id": "awe", "strength": 8}])
        await _log_book(client, hb, t, [{"emotion_id": "awe", "strength": 8}])
    await _refresh((await _me(client, ha))["id"])

    matches = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"]
    for m in matches:
        await client.post(f"/api/resonance/{m['match_id']}/respond", json={"accept": False}, headers=ha)

    await _refresh((await _me(client, ha))["id"])
    assert (await client.get("/api/resonance/matches", headers=ha)).json()["matches"] == []


async def test_reach_is_rate_limited_per_day(client):
    """Reaching out is the harvesting vector, so the cap is per account per day."""
    from app.services.resonance_service import REACH_DAILY_LIMIT

    ha = await _user(client, "eli")
    titles = ["Piranesi", "Beloved", "Dune", "Stoner", "Ubik", "Solaris", "Ada"]
    for t in titles:
        await _log_book(client, ha, t, [{"emotion_id": "awe", "strength": 8}])
    for i, t in enumerate(titles):
        h = await _user(client, f"target{i}")
        await _log_book(client, h, t, [{"emotion_id": "awe", "strength": 8}])
    await _refresh((await _me(client, ha))["id"])

    sent = 0
    for _ in range(REACH_DAILY_LIMIT + 2):
        matches = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"]
        pending = [m for m in matches if m["status"] == "suggested"]
        if not pending:
            break
        r = await client.post(
            f"/api/resonance/{pending[0]['match_id']}/reach", json={"note": "hi"}, headers=ha
        )
        if r.status_code == 429:
            break
        assert r.status_code == 200, r.text
        sent += 1

    assert sent == REACH_DAILY_LIMIT


# ── Threads ──

async def _connected_thread(client, names=("fin", "gus")):
    ha, hb = await _pair(client, names=names)
    match_id = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]["match_id"]
    await client.post(f"/api/resonance/{match_id}/reach", json={"note": "opening note"}, headers=ha)
    r = await client.post(f"/api/resonance/{match_id}/respond", json={"accept": True}, headers=hb)
    return ha, hb, r.json()["thread_id"]


async def test_thread_opens_with_the_notes_already_in_it(client):
    ha, hb, thread_id = await _connected_thread(client)
    r = await client.get(f"/api/threads/{thread_id}/messages", headers=hb)
    assert r.status_code == 200
    bodies = [m["body"] for m in r.json()["messages"]]
    assert bodies == ["opening note"]


async def test_free_text_messaging_both_ways(client):
    ha, hb, thread_id = await _connected_thread(client, names=("hana", "ivo"))

    r = await client.post(
        f"/api/threads/{thread_id}/messages",
        json={"body": "Completely unrelated to books: what's your coffee order?"},
        headers=hb,
    )
    assert r.status_code == 201, r.text
    assert r.json()["is_mine"] is True

    r = await client.get(f"/api/threads/{thread_id}/messages", headers=ha)
    messages = r.json()["messages"]
    assert len(messages) == 2
    assert messages[-1]["handle"] == "ivo"
    assert messages[-1]["is_mine"] is False


async def test_open_letters_carry_last_activity_and_the_readers_own_unread(client):
    """UI brief: the open-letters list shows when a thread last moved and an
    unread dot — the reader's own state only, cleared by opening the thread."""
    ha, hb, thread_id = await _connected_thread(client, names=("jon", "kit"))

    def row(resp):
        [m] = [m for m in resp.json()["matches"] if m["thread_id"] == thread_id]
        return m

    before = row(await client.get("/api/resonance/matches", headers=ha))
    assert before["unread"] is False and before["last_activity_at"]

    r = await client.post(f"/api/threads/{thread_id}/messages", json={"body": "a letter"}, headers=hb)
    assert r.status_code == 201, r.text
    a_view = row(await client.get("/api/resonance/matches", headers=ha))
    assert a_view["unread"] is True
    assert a_view["last_activity_at"] >= before["last_activity_at"]
    # The sender has nothing waiting, and learns nothing about the reader.
    assert row(await client.get("/api/resonance/matches", headers=hb))["unread"] is False

    await client.get(f"/api/threads/{thread_id}/messages", headers=ha)
    assert row(await client.get("/api/resonance/matches", headers=ha))["unread"] is False


async def test_after_poll_sees_new_messages_past_the_first_page(client):
    # A poll must keep seeing new mail even once a thread is long — `after`
    # reads forward from a cursor instead of re-fetching page one.
    ha, hb, thread_id = await _connected_thread(client, names=("moss", "nia"))
    r = await client.get(f"/api/threads/{thread_id}/messages", headers=ha)
    cursor = r.json()["messages"][-1]["created_at"]

    r = await client.post(
        f"/api/threads/{thread_id}/messages", json={"body": "still here?"}, headers=hb,
    )
    assert r.status_code == 201

    r = await client.get(
        f"/api/threads/{thread_id}/messages", params={"after": cursor}, headers=ha,
    )
    assert r.status_code == 200
    bodies = [m["body"] for m in r.json()["messages"]]
    assert bodies == ["still here?"]
    assert r.json()["next_before"] is None


# ── Reply + reactions ──

async def test_reacting_to_a_letter_is_idempotent_and_visible_to_both_readers(client):
    ha, hb, thread_id = await _connected_thread(client, names=("wren", "otto"))
    mid = (await client.get(f"/api/threads/{thread_id}/messages", headers=ha)).json()["messages"][0]["id"]

    react = lambda h, kind, on=True: client.post(
        f"/api/threads/{thread_id}/messages/{mid}/react", json={"kind": kind, "on": on}, headers=h,
    )

    r = await react(hb, "love")
    assert r.status_code == 200, r.text
    assert r.json() == {"my_reactions": ["love"], "reaction_counts": {"love": 1}}

    # Reacting again doesn't double-count; unlike Echo this isn't author-only —
    # the sender (ha) sees it too.
    await react(hb, "love")
    messages = (await client.get(f"/api/threads/{thread_id}/messages", headers=ha)).json()["messages"]
    reacted = next(m for m in messages if m["id"] == mid)
    assert reacted["reaction_counts"] == {"love": 1}
    assert reacted["my_reactions"] == []  # ha didn't react; this is ha's own state

    r = await react(hb, "love", on=False)
    assert r.json() == {"my_reactions": [], "reaction_counts": {}}


async def test_reacting_notifies_the_letters_author_but_not_on_removal(client):
    from sqlalchemy import select
    from app.models.notification import Notification
    from app.models.resonance import ResonanceMessage
    from app.database import async_session

    ha, hb, thread_id = await _connected_thread(client, names=("piper", "quinn"))
    mid = (await client.get(f"/api/threads/{thread_id}/messages", headers=ha)).json()["messages"][0]["id"]

    react = lambda h, kind, on=True: client.post(
        f"/api/threads/{thread_id}/messages/{mid}/react", json={"kind": kind, "on": on}, headers=h,
    )

    r = await react(hb, "chills")
    assert r.status_code == 200, r.text

    async with async_session() as s:
        author_id = (await s.execute(
            select(ResonanceMessage.sender_id).where(ResonanceMessage.id == uuid.UUID(mid))
        )).scalar_one()
        n = (await s.execute(
            select(Notification).where(Notification.kind == "chat_reaction")
        )).scalars().first()

    assert n is not None
    assert n.user_id == author_id
    assert n.payload["message_id"] == mid
    assert n.payload["kind"] == "whoa"

    # Un-reacting is not news — no second notification for the removal.
    await react(hb, "chills", on=False)
    async with async_session() as s:
        count = len((await s.execute(
            select(Notification).where(Notification.kind == "chat_reaction")
        )).scalars().all())
    assert count == 1


async def test_switching_ones_own_reaction_updates_the_kind_without_inflating_the_count(client):
    """One reader changing their mind about which reaction to leave is still
    ONE reader — `count` must not read as if a second person reacted, and the
    payload's `kind` must reflect the reaction that's actually live now, not
    whichever one happened to be first."""
    from sqlalchemy import select
    from app.models.notification import Notification
    from app.database import async_session

    ha, hb, thread_id = await _connected_thread(client, names=("robin", "sasha"))
    mid = (await client.get(f"/api/threads/{thread_id}/messages", headers=ha)).json()["messages"][0]["id"]

    react = lambda h, kind, on=True: client.post(
        f"/api/threads/{thread_id}/messages/{mid}/react", json={"kind": kind, "on": on}, headers=h,
    )

    await react(hb, "love")
    r = await react(hb, "whoa")  # takes the place of the first
    assert r.json() == {"my_reactions": ["whoa"], "reaction_counts": {"whoa": 1}}

    async with async_session() as s:
        n = (await s.execute(
            select(Notification).where(Notification.kind == "chat_reaction")
        )).scalars().first()

    assert n.payload["count"] == 1
    assert n.payload["kind"] == "whoa"
    assert n.payload["actors"] == ["sasha"]


async def test_reply_quotes_the_earlier_letter(client):
    ha, hb, thread_id = await _connected_thread(client, names=("wren", "otto"))
    original = (await client.get(f"/api/threads/{thread_id}/messages", headers=ha)).json()["messages"][0]

    r = await client.post(
        f"/api/threads/{thread_id}/messages",
        json={"body": "yes, exactly that", "reply_to_id": original["id"]},
        headers=hb,
    )
    assert r.status_code == 201, r.text
    assert r.json()["reply_to"] == {"id": original["id"], "handle": "wren", "body": "opening note"}


async def _connected_thread_on(client, names, title):
    """Like `_connected_thread`, but on a book of its own — needed whenever a
    test opens two threads at once, so the second pair's match isn't found
    against the first pair's book (`_connected_thread`'s default "Piranesi")."""
    ha, hb = await _pair(client, names=names, title=title)
    match_id = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]["match_id"]
    await client.post(f"/api/resonance/{match_id}/reach", json={"note": "opening note"}, headers=ha)
    r = await client.post(f"/api/resonance/{match_id}/respond", json={"accept": True}, headers=hb)
    return ha, hb, r.json()["thread_id"]


async def test_cannot_reply_to_a_letter_in_someone_elses_thread(client):
    ha, hb, thread_id_1 = await _connected_thread(client, names=("wren", "otto"))
    _hc, _hd, thread_id_2 = await _connected_thread_on(client, ("iris", "jace"), "The Employees")
    other_thread_msg = (await client.get(
        f"/api/threads/{thread_id_2}/messages", headers=_hc,
    )).json()["messages"][0]["id"]

    r = await client.post(
        f"/api/threads/{thread_id_1}/messages",
        json={"body": "quoting the wrong thread", "reply_to_id": other_thread_msg},
        headers=ha,
    )
    assert r.status_code == 400


async def test_outsiders_cannot_read_or_write_a_thread(client):
    _, _, thread_id = await _connected_thread(client, names=("jem", "kit"))
    outsider = await _user(client, "lurker")

    assert (await client.get(f"/api/threads/{thread_id}/messages", headers=outsider)).status_code == 404
    r = await client.post(f"/api/threads/{thread_id}/messages", json={"body": "hi"}, headers=outsider)
    assert r.status_code == 404


async def test_no_thread_before_both_sides_accept(client):
    ha, hb = await _pair(client, names=("moss", "nel"))
    match_id = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]["match_id"]
    r = await client.post(f"/api/resonance/{match_id}/reach", json={"note": "hi"}, headers=ha)
    assert r.json()["thread_id"] is None
    assert (await client.get("/api/threads", headers=ha)).json() == []


async def test_block_on_thread_closes_it_and_blocks_everywhere(client):
    ha, hb, thread_id = await _connected_thread(client, names=("ora", "pax"))

    assert (await client.post(f"/api/threads/{thread_id}/block", headers=hb)).status_code == 204

    # The conversation stops for both sides...
    r = await client.post(f"/api/threads/{thread_id}/messages", json={"body": "still there?"}, headers=ha)
    assert r.status_code == 400
    assert (await client.get("/api/threads", headers=hb)).json() == []

    # ...and the block is the ordinary cross-surface one, so they can't be
    # rematched either.
    await _refresh((await _me(client, ha))["id"])
    assert (await client.get("/api/resonance/matches", headers=ha)).json()["matches"] == []


async def test_report_on_thread_is_filed_and_blocks_by_default(client):
    from sqlalchemy import select

    from app.database import async_session
    from app.models.social import Report

    ha, hb, thread_id = await _connected_thread(client, names=("quil", "rex"))
    r = await client.post(
        f"/api/threads/{thread_id}/report", json={"category": "harassment"}, headers=hb
    )
    assert r.status_code == 202

    async with async_session() as db:
        reports = (await db.execute(select(Report).where(Report.target_type == "thread"))).scalars().all()
    assert len(reports) == 1
    assert reports[0].category == "harassment"

    r = await client.post(f"/api/threads/{thread_id}/messages", json={"body": "hello?"}, headers=ha)
    assert r.status_code == 400


async def test_mutual_reach_connects_without_either_reading_the_other(client):
    ha, hb = await _pair(client, names=("sol", "tam"))
    match_id = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]["match_id"]

    await client.post(f"/api/resonance/{match_id}/reach", json={"note": "from sol"}, headers=ha)
    r = await client.post(f"/api/resonance/{match_id}/reach", json={"note": "from tam"}, headers=hb)

    assert r.status_code == 200, r.text
    assert r.json()["status"] == "connected"
    thread_id = r.json()["thread_id"]

    bodies = [
        m["body"]
        for m in (await client.get(f"/api/threads/{thread_id}/messages", headers=ha)).json()["messages"]
    ]
    assert sorted(bodies) == ["from sol", "from tam"]


# ── Image attachments ──

_PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 20  # magic bytes only — sniffing doesn't decode the image


async def test_sending_an_image_message_and_fetching_it_back(client):
    ha, hb, thread_id = await _connected_thread(client, names=("uma", "vic"))

    r = await client.post(
        f"/api/threads/{thread_id}/messages/image",
        data={"body": "look at this page"},
        files={"file": ("page.png", _PNG, "image/png")},
        headers=ha,
    )
    assert r.status_code == 201, r.text
    mid = r.json()["id"]
    url = r.json()["attachment_url"]
    assert url == f"/threads/{thread_id}/messages/{mid}/attachment"

    fetched = await client.get(f"/api{url}", headers=hb)
    assert fetched.status_code == 200
    assert fetched.headers["content-type"] == "image/png"
    assert fetched.content == _PNG

    # The listing carries the same URL, so a page reload can still show it.
    listed = (await client.get(f"/api/threads/{thread_id}/messages", headers=hb)).json()["messages"]
    assert next(m for m in listed if m["id"] == mid)["attachment_url"] == url


async def test_a_non_party_cannot_fetch_a_letters_attachment(client):
    ha, hb, thread_id = await _connected_thread(client, names=("wade", "xia"))
    r = await client.post(
        f"/api/threads/{thread_id}/messages/image",
        data={"body": "for us only"},
        files={"file": ("p.png", _PNG, "image/png")},
        headers=ha,
    )
    mid = r.json()["id"]

    stranger = await _user(client, "yara")
    r = await client.get(f"/api/threads/{thread_id}/messages/{mid}/attachment", headers=stranger)
    assert r.status_code == 404


async def test_a_non_image_upload_is_refused(client):
    ha, hb, thread_id = await _connected_thread(client, names=("zeke", "aria"))
    r = await client.post(
        f"/api/threads/{thread_id}/messages/image",
        data={"body": "not a real image"},
        files={"file": ("notes.txt", b"just text", "text/plain")},
        headers=ha,
    )
    assert r.status_code == 400


async def test_an_oversized_image_is_refused(client):
    from app.config import get_settings
    ha, hb, thread_id = await _connected_thread(client, names=("bodie", "cleo"))
    too_big = b"\x89PNG\r\n\x1a\n" + b"0" * (get_settings().CHAT_MAX_ATTACHMENT_BYTES + 1)
    r = await client.post(
        f"/api/threads/{thread_id}/messages/image",
        data={"body": "huge"},
        files={"file": ("big.png", too_big, "image/png")},
        headers=ha,
    )
    assert r.status_code == 413


async def test_the_reply_note_never_comes_before_the_note_it_answers(client):
    """Found in the 390px pass for the fix brief. Both opening notes were
    inserted in one transaction, so they shared created_at (now() is the
    transaction's time) and their order fell to a random UUID: about half the
    time the reply sat above the note it answers. Repeated so a coin-flip order
    can't pass by luck."""
    for i in range(8):
        ha, hb = await _pair(client, names=(f"ord{i}a", f"ord{i}b"), title=f"Book {i}")
        match_id = (await client.get("/api/resonance/matches", headers=ha)).json()["matches"][0]["match_id"]
        await client.post(f"/api/resonance/{match_id}/reach", json={"note": "the opening note"}, headers=ha)
        r = await client.post(f"/api/resonance/{match_id}/respond",
                              json={"accept": True, "note": "the reply"}, headers=hb)
        msgs = (await client.get(f"/api/threads/{r.json()['thread_id']}/messages", headers=hb)).json()["messages"]
        assert [m["body"] for m in msgs] == ["the opening note", "the reply"], i

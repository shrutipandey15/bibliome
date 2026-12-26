"""Echoes without an account: only what its author opened, and only replies written since."""

from sqlalchemy import select, text

import pytest

from app.models.echo import Echo
from app.routers import echo as routes
from tests.test_book_aggregates import _auth
from tests.test_echo import _post_echo


@pytest.fixture(autouse=True)
def _fresh():
    for lim in (routes.public_read_limiter, routes.echo_write_limiter):
        lim._hits.clear()


async def _open(client):
    r = await client.get("/api/public/echoes")
    assert r.status_code == 200, r.text
    return [e["body"] for e in r.json()["echoes"]]


async def test_the_author_decides_and_can_change_their_mind(client, db):
    ana, bo = await _auth(client, "ana@example.com", "ana"), await _auth(client, "bob@example.com", "bobby")
    await _post_echo(client, ana, body="for members", visibility="community")
    await _post_echo(client, ana, body="for anyone", visibility="public")
    assert await _open(client) == ["for anyone"]

    closed = (await db.execute(select(Echo).where(Echo.body == "for members"))).scalar_one()
    path = f"/api/public/echoes/{closed.id}"
    assert (await client.get(path)).status_code == 404

    # A reply made while it was members only stays that way; a later one is open.
    await client.post(f"/api/echoes/{closed.id}/replies", json={"body": "between us"}, headers=bo)
    assert (await client.patch(f"/api/echoes/{closed.id}", json={"visibility": "public"}, headers=bo)).status_code == 404
    assert (await client.patch(f"/api/echoes/{closed.id}", json={"visibility": "public"})).status_code in (401, 403)
    assert (await client.patch(f"/api/echoes/{closed.id}", json={"visibility": "public"}, headers=ana)).status_code == 204
    assert (await client.get(path)).json()["replies"] == []
    await client.post(f"/api/echoes/{closed.id}/replies", json={"body": "out loud"}, headers=bo)
    # Saying "public" again must not move the line and hide it.
    await client.patch(f"/api/echoes/{closed.id}", json={"visibility": "public"}, headers=ana)
    assert [r["body"] for r in (await client.get(path)).json()["replies"]] == ["out loud"]
    feed = (await client.get("/api/public/echoes")).json()["echoes"]
    assert [r["body"] for e in feed for r in e["replies_preview"]] == ["out loud"]
    both = (await client.get(f"/api/echoes/{closed.id}", headers=bo)).json()["replies"]
    assert [r["body"] for r in both] == ["between us", "out loud"]

    await client.patch(f"/api/echoes/{closed.id}", json={"visibility": "community"}, headers=ana)
    assert (await client.get(path)).status_code == 404 and await _open(client) == ["for anyone"]


async def test_nothing_about_reactions_or_ownership_leaks_and_replying_needs_an_account(client):
    ana = await _auth(client, "ana@example.com", "ana")
    echo = (await _post_echo(client, ana, visibility="public")).json()["echo"]
    [seen] = (await client.get("/api/public/echoes", params={"book_title": "Piranesi"})).json()["echoes"]
    assert set(seen) == {"id", "handle", "book_title", "book_author", "primary_emotion", "secondary_emotion",
                         "body", "created_at", "replies_preview", "has_more_replies"}
    assert (await client.get("/api/public/echoes", params={"book_title": "Circe"})).json()["echoes"] == []
    r = await client.post(f"/api/echoes/{echo['id']}/replies", json={"body": "hi"})
    assert r.status_code in (401, 403)


async def test_held_and_removed_echoes_are_not_open(client, db):
    ana = await _auth(client, "ana@example.com", "ana")
    for state in ("held", "removed"):
        echo = (await _post_echo(client, ana, visibility="public")).json()["echo"]
        await db.execute(text("UPDATE echoes SET status = :s WHERE id = :i"), {"s": state, "i": echo["id"]})
        await db.commit()
        assert (await client.get(f"/api/public/echoes/{echo['id']}")).status_code == 404
    assert await _open(client) == []


async def test_a_private_profile_gives_away_nothing_but_the_handle(client, db):
    await _auth(client, "ana@example.com", "ana")
    bo = await _auth(client, "bob@example.com", "bobby")
    await db.execute(text("UPDATE users SET personality_type='The Grief Romantic', bio='me', display_name='Ana P'"))
    await db.commit()
    seen = (await client.get("/api/profile/ana", headers=bo)).json()
    assert {k: v for k, v in seen.items() if k != "canonical_handle"} == {"restricted": True, "handle": "ana"}

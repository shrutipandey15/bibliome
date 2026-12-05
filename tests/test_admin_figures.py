"""Admin figures that read wrong (fix brief 2, #41, #43)."""

import pytest
from sqlalchemy import update

from app.models.book import Book
from app.models.user import User

pytestmark = pytest.mark.asyncio


async def _login(client, name):
    await client.post("/api/auth/register", json={
        "email": f"{name}@example.com", "username": name, "password": "hunter2pass"})
    r = await client.post("/api/auth/login", json={"email": f"{name}@example.com", "password": "hunter2pass"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _admin(client, db, name):
    await _login(client, name)
    await db.execute(update(User).where(User.username == name).values(is_admin=True))
    await db.commit()
    return await _login(client, name)


async def test_avg_popularity_is_over_books_someone_added(client, db):
    """#41: every search result is cached in the catalog at popularity 0, so the
    average over the whole catalog was ~0.04 and printed as 0 while the books
    readers had added sat at 1–2."""
    for i in range(48):
        db.add(Book(title=f"Search hit {i}", title_normalized=f"search hit {i}", popularity=0))
    for i, pop in enumerate([1, 2]):
        db.add(Book(title=f"Added {i}", title_normalized=f"added {i}", popularity=pop))
    await db.commit()
    h = await _admin(client, db, "catadmin")
    body = (await client.get("/api/admin/catalog/stats", headers=h)).json()
    assert body["avg_popularity"] == 1.5
    assert body["total_books"] == 50


async def test_dashboard_carries_median_books_per_reader(client, db):
    """#43: 2,272 of 2,359 books came from one importer. The median reader is the
    figure that importer can't move."""
    counts = {"heavy": 9, "mid": 3, "light": 2}
    for name, n in counts.items():
        h = await _login(client, name)
        for i in range(n):
            r = await client.post("/api/entries", json={"title": f"{name} {i}", "status": "want_to_read"}, headers=h)
            assert r.status_code in (200, 201), r.text
    await _login(client, "nobooks")      # no books: not a reader yet
    h = await _admin(client, db, "dashadmin")
    body = (await client.get("/api/admin/dashboard", headers=h)).json()
    assert body["total_entries"] == 14
    assert body["median_books_per_reader"] == 3

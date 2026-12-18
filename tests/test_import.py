"""Library import tests (B2.7)."""

import pytest

pytestmark = pytest.mark.asyncio

GOODREADS_CSV = (
    "Book Id,Title,Author,ISBN,ISBN13,Exclusive Shelf,Date Read\n"
    '1,Beloved,Toni Morrison,="0","=""9781400033416""",read,2026/01/15\n'
    "2,Wanting Book,Some Author,,,to-read,\n"
    "3,Reading Now,Another Author,,,currently-reading,\n"
)

STORYGRAPH_CSV = (
    "Title,Authors,ISBN/UID,Read Status,Last Date Read\n"
    "The Overstory,Richard Powers,9780393635225,read,2026/02/01\n"
)


async def _auth(client, email="imp@example.com", username="importer"):
    await client.post("/api/auth/register", json={
        "email": email, "username": username, "password": "hunter2pass",
    })
    r = await client.post("/api/auth/login", json={"email": email, "password": "hunter2pass"})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def _upload(client, headers, csv_text):
    return await client.post(
        "/api/entries/import",
        files={"file": ("export.csv", csv_text, "text/csv")},
        headers=headers,
    )


async def test_goodreads_import_maps_status_and_dates(client):
    headers = await _auth(client)
    r = await _upload(client, headers, GOODREADS_CSV)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["parsed"] == 3
    assert body["imported"] == 3

    r = await client.get("/api/entries", headers=headers)
    entries = {e["title"]: e for e in r.json()["entries"]}
    assert entries["Beloved"]["status"] == "finished"
    assert entries["Beloved"]["finished_at"] == "2026-01-15"
    assert entries["Beloved"]["isbn"] == "9781400033416"   # unwrapped from ="..."
    assert entries["Wanting Book"]["status"] == "want_to_read"
    assert entries["Reading Now"]["status"] == "reading"


async def test_import_dedupes_against_existing_and_within_file(client):
    headers = await _auth(client)
    await _upload(client, headers, GOODREADS_CSV)
    # Re-uploading the same file imports nothing.
    r = await _upload(client, headers, GOODREADS_CSV)
    assert r.json()["imported"] == 0
    assert r.json()["skipped"] == 3


async def test_storygraph_import(client):
    headers = await _auth(client, "sg@example.com", "sguser")
    r = await _upload(client, headers, STORYGRAPH_CSV)
    assert r.status_code == 200
    assert r.json()["imported"] == 1
    r = await client.get("/api/entries?q=overstory", headers=headers)
    assert r.json()["total"] == 1


GOODREADS_FULL_CSV = (
    "Book Id,Title,Author,ISBN,ISBN13,My Rating,Exclusive Shelf,Bookshelves,My Review,Private Notes,Date Read\n"
    '1,Loved It,A Writer,,,5.0,read,"favourites, read",First line<br/><br/>It&#39;s good,mine only,2025/03/01\n'
    '2,Stopped It,B Writer,,,0,did-not-finish,"did-not-finish, favourites",,,\n'
    '3,Someday,C Writer,,,4,to-read,to-read,,,\n'
)


async def test_import_keeps_the_readers_own_words_stars_and_shelves(client):
    """G: the review and private notes become notes (HTML made plain), stars are
    kept for ordering only, DNF is set down, and custom shelves come back for
    the collections offer — never the status shelves."""
    headers = await _auth(client, "full@example.com", "fulluser")
    r = await _upload(client, headers, GOODREADS_FULL_CSV)
    assert r.status_code == 200, r.text
    body = r.json()
    assert [s["name"] for s in body["shelves"]] == ["favourites"]
    assert len(body["shelves"][0]["entry_ids"]) == 2

    entries = {e["title"]: e for e in (await client.get("/api/entries", headers=headers)).json()["entries"]}
    loved = entries["Loved It"]
    assert loved["notes"] == "First line\n\nIt's good\n\nmine only"
    assert loved["imported_rating"] == 5
    assert loved["emotions"] == [] and loved["intensity"] is None   # stars are never a feeling
    assert entries["Stopped It"]["status"] == "abandoned"
    assert entries["Stopped It"]["imported_rating"] is None          # 0 = unrated
    assert entries["Someday"]["imported_rating"] is None             # never opened


async def test_a_book_already_shelved_still_joins_its_goodreads_shelf(client):
    headers = await _auth(client, "dupe@example.com", "dupeuser")
    r = await client.post("/api/entries", json={"title": "Loved It", "author": "A Writer"}, headers=headers)
    existing = r.json()["id"]
    r = await _upload(client, headers, GOODREADS_FULL_CSV)
    body = r.json()
    assert body["skipped"] == 1
    favourites = body["shelves"][0]
    assert favourites["name"] == "favourites"
    assert existing in favourites["entry_ids"] and len(favourites["entry_ids"]) == 2

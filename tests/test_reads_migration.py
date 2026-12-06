"""Migrations 048–050 up and down on seeded data, with nothing lost.

Runs the real alembic chain against its own throwaway database (never
bibliome_test, which the rest of the suite drops and recreates, and never a real
one): migrate to 047, seed, upgrade to head, check, downgrade to 047, and check
the seeded rows came back exactly as they were.
"""
import asyncio
import os
import subprocess
import sys
import uuid
from pathlib import Path
from urllib.parse import urlparse

import pytest

ROOT = Path(__file__).resolve().parents[1]
DB = "bibliome_migrate_test"
_p = urlparse(os.environ["DATABASE_URL"].replace("+asyncpg", ""))
_ADMIN = dict(host=_p.hostname or "localhost", port=_p.port or 5432,
              user=_p.username or "postgres", password=_p.password or "postgres")
URL = f"postgresql+asyncpg://{_ADMIN['user']}:{_ADMIN['password']}@{_ADMIN['host']}:{_ADMIN['port']}/{DB}"


def _alembic(*args):
    env = {**os.environ, "DATABASE_URL": URL, "PYTHONPATH": os.pathsep.join(sys.path)}
    r = subprocess.run([sys.executable, "-m", "alembic", *args], cwd=ROOT, env=env,
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-3000:]
    return r.stderr


async def _admin(sql):
    import asyncpg
    conn = await asyncpg.connect(database="postgres", **_ADMIN)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


async def _run(fn):
    import asyncpg
    conn = await asyncpg.connect(database=DB, **_ADMIN)
    try:
        return await fn(conn)
    finally:
        await conn.close()


U, OTHER = uuid.uuid4(), uuid.uuid4()
FULL, REREAD, TBR, SETDOWN, DUNE1, DUNE2 = (uuid.uuid4() for _ in range(6))
ECHO_LINK, ECHO_AMBIG, ECHO_OTHER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
MOMENT = uuid.uuid4()


async def _seed(c):
    for uid, name in ((U, "seeded"), (OTHER, "other")):
        await c.execute("INSERT INTO users (id, email, username, password_hash, handle) "
                        "VALUES ($1, $2, $3, 'x', $3)", uid, f"{name}@example.com", name)
    rows = [
        (FULL, U, "The Hobbit", "J.R.R. Tolkien", "finished", 9, "In a hole", "notes\n\nmore", "loved", "2026-01-02"),
        (REREAD, U, "Dune", "Frank Herbert", "reread", 7, None, None, "liked", "2025-05-05"),
        (TBR, U, "Piranesi", None, "want_to_read", None, None, None, None, None),
        (SETDOWN, U, "Ulysses", None, "abandoned", None, None, None, None, None),
        (DUNE1, OTHER, "Emma", None, "finished", None, None, None, None, None),
        (DUNE2, OTHER, "Emma", None, "finished", None, None, None, None, None),
    ]
    for eid, uid, t, a, s, i, q, n, v, f in rows:
        await c.execute(
            "INSERT INTO book_entries (id, user_id, title, author, status, intensity, quote, notes, "
            "verdict, finished_at, dnf_reason) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::text::date,$11)",
            eid, uid, t, a, s, i, q, n, v, f, "bored" if s == "abandoned" else None)
    for eid, slug, n in ((FULL, "comfort", 9), (FULL, "awe", 6), (REREAD, "awe", 7)):
        await c.execute("INSERT INTO entry_emotions (id, entry_id, emotion_id, strength) "
                        "VALUES ($1,$2,$3,$4)", uuid.uuid4(), eid, slug, n)
    for echo_id, uid, title in ((ECHO_LINK, U, "the hobbit"), (ECHO_AMBIG, OTHER, "Emma"),
                                (ECHO_OTHER, OTHER, "The Hobbit")):
        await c.execute("INSERT INTO echoes (id, author_id, book_title, body) VALUES ($1,$2,$3,'x')",
                        echo_id, uid, title)
    await c.execute("INSERT INTO dna_moments (id, user_id, entry_id, kind, emotion) "
                    "VALUES ($1,$2,$3,'first','comfort')", MOMENT, U, FULL)


async def _snapshot(c):
    return {
        "entries": [tuple(r) for r in await c.fetch("SELECT * FROM book_entries ORDER BY id")],
        "emotions": [tuple(r) for r in await c.fetch("SELECT * FROM entry_emotions ORDER BY id")],
        "echoes": [tuple(r) for r in await c.fetch("SELECT * FROM echoes ORDER BY id")],
        "moments": [tuple(r) for r in await c.fetch("SELECT * FROM dna_moments ORDER BY id")],
    }


async def _after_upgrade(c):
    reads = {r["entry_id"]: r for r in await c.fetch("SELECT * FROM entry_reads")}
    assert set(reads) == {FULL, REREAD, TBR, SETDOWN, DUNE1, DUNE2}
    assert all(r["read_number"] == 1 for r in reads.values())
    full = reads[FULL]
    assert (full["status"], full["intensity"], full["quote"], full["notes"], full["verdict"],
            str(full["finished_at"])) == ("finished", 9, "In a hole", "notes\n\nmore", "loved", "2026-01-02")
    feelings = {(r["emotion_id"], r["strength"]) for r in await c.fetch(
        "SELECT emotion_id, strength FROM entry_read_emotions WHERE read_id = $1", full["id"])}
    assert feelings == {("comfort", 9), ("awe", 6)}
    # The old resting 'reread': Read 1, finished, its date kept, no Read 2.
    assert reads[REREAD]["status"] == "finished" and reads[REREAD]["was_reread"]
    assert str(reads[REREAD]["finished_at"]) == "2025-05-05"
    assert await c.fetchval("SELECT status FROM book_entries WHERE id = $1", REREAD) == "finished"
    assert reads[SETDOWN]["dnf_reason"] == "bored" and reads[SETDOWN]["set_down_at"] is None
    assert reads[TBR]["status"] == "want_to_read"
    # Echoes: own entry by normalised title; ambiguous and other readers' left alone.
    links = {r["id"]: (r["entry_id"], r["read_number"]) for r in await c.fetch("SELECT * FROM echoes")}
    assert links[ECHO_LINK] == (FULL, 1)
    assert links[ECHO_AMBIG] == (None, None)
    assert links[ECHO_OTHER] == (None, None)
    assert await c.fetchval("SELECT read_id FROM dna_moments WHERE id = $1", MOMENT) == full["id"]


def test_reads_migrations_round_trip():
    try:
        asyncio.run(_admin(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))
        asyncio.run(_admin(f"CREATE DATABASE {DB}"))
    except Exception as e:  # pragma: no cover
        pytest.skip(f"Postgres unavailable: {e}")
    try:
        _alembic("upgrade", "047_dna_moments")
        asyncio.run(_run(_seed))
        before = asyncio.run(_run(_snapshot))

        log = _alembic("upgrade", "head")
        assert "1 ambiguous left unlinked" in log
        asyncio.run(_run(_after_upgrade))

        _alembic("downgrade", "047_dna_moments")
        after = asyncio.run(_run(_snapshot))
        assert after == before

        _alembic("upgrade", "head")             # and it goes up again cleanly
        asyncio.run(_run(_after_upgrade))
    finally:
        asyncio.run(_admin(f"DROP DATABASE IF EXISTS {DB} WITH (FORCE)"))

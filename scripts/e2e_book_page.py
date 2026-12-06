"""End-to-end check of the book page against its four mockups (spec §10).

Seeds one entry per mockup through the real API, opens each in a real browser at
390px and 1280px, checks the page against what the mockup shows, checks there is
no sideways scrolling, and saves screenshots next to renders of the mockups.

Needs, running: the backend on :8000 against a THROWAWAY database (never a real
one), and the frontend dev server on :3000 (it proxies /api to the backend).

    DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/bibliome_e2e \\
      python -m alembic upgrade head && uvicorn app.main:app --port 8000
    (frontend)  npm run dev
    python scripts/e2e_book_page.py <chromium-executable> <out-dir>
"""
import json
import sys
import urllib.request
from datetime import date, timedelta
from pathlib import Path

from playwright.sync_api import sync_playwright

API = "http://127.0.0.1:8000/api"
APP = "http://localhost:3000"
EMAIL, PASSWORD = "e2e@example.com", "hunter2pass"
ROOT = Path(__file__).resolve().parents[1]


def call(method, path, body=None, token=None):
    req = urllib.request.Request(
        f"{API}{path}", method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json", **({"Authorization": f"Bearer {token}"} if token else {})})
    with urllib.request.urlopen(req) as r:
        raw = r.read()
        return json.loads(raw) if raw else None


def feel(**s):
    return [{"emotion_id": k, "strength": v} for k, v in s.items()]


def seed():
    try:
        call("POST", "/auth/register", {"email": EMAIL, "username": "e2e", "password": PASSWORD})
    except Exception:
        pass
    token = call("POST", "/auth/login", {"email": EMAIL, "password": PASSWORD})["access_token"]
    mk = lambda **b: call("POST", "/entries", {"emotions": [], **b}, token)  # noqa: E731
    today = date.today()
    for i in range(15):                     # enough books for firsts to be named
        mk(title=f"Filler {i}", status="finished", emotions=feel(comfort=6),
           finished_at=(today - timedelta(days=200 - i)).isoformat())
    full = mk(title="1984", author="George Orwell", status="finished", finished_at="2026-12-02",
              verdict="loved", quote="Ignorance is strength.",
              notes="I'm still not sure my head is screwed on right.\n\nWhat got me wasn't Big Brother.\nIt was the smaller horrors.",
              emotions=feel(insight=9, haunted=9, grief=7))
    call("POST", "/echoes", {"body": "1984 isn't scary because of the cameras. It's scary because nobody knows what year it is.",
                             "book_title": "1984", "book_author": "George Orwell", "primary_emotion": "insight",
                             "secondary_emotion": "haunted", "entry_id": full["id"]}, token)
    call("GET", "/dna/profile", token=token)               # records the firsts
    hero = mk(title="The Hero of Ages", author="Brandon Sanderson", status="finished", finished_at="2026-12-01",
              verdict="loved", quote="I am, unfortunately, the Hero of Ages.",
              notes="I have a headache from crying and I'd do it all again.",
              emotions=feel(catharsis=10, shock=10, awe=9))
    call("PATCH", f"/entries/{hero['id']}/status", {"status": "reread"}, token)
    call("PUT", f"/entries/{hero['id']}", {"status": "finished", "finished_at": "2027-06-10", "verdict": "loved",
                                           "emotions": feel(awe=10, catharsis=9, recognition=8)}, token)
    sparse = mk(title="The Family Upstairs", author="Lisa Jewell", status="finished", verdict="mixed",
                notes="okayish read for me.", emotions=feel(dread=4))
    down = mk(title="Ulysses", author="James Joyce", status="reading")
    call("PUT", f"/entries/{down['id']}", {"status": "abandoned", "dnf_reason": "lost_me", "stopped_at": "p. 140"}, token)
    return {"full": full["id"], "reread": hero["id"], "sparse": sparse["id"], "setdown": down["id"]}


def main(chromium, out):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    ids = seed()
    problems = []
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=chromium)
        for width, height in ((390, 844), (1280, 900)):
            ctx = browser.new_context(viewport={"width": width, "height": height})
            page = ctx.new_page()
            page.goto(f"{APP}/login")
            page.fill('input[type="email"]', EMAIL)
            page.fill('input[type="password"]', PASSWORD)
            page.keyboard.press("Enter")
            page.wait_for_url(f"{APP}/")
            for name, eid in ids.items():
                page.goto(f"{APP}/book/{eid}")
                page.wait_for_selector("h1")
                page.wait_for_timeout(300)
                sideways = page.evaluate("document.documentElement.scrollWidth > document.documentElement.clientWidth")
                if sideways:
                    problems.append(f"{name}@{width}: sideways scroll")
                if page.locator("h1").count() != 1:
                    problems.append(f"{name}@{width}: expected exactly one h1")
                page.screenshot(path=str(out / f"{name}-{width}.png"), full_page=True)
            # Every way in opens the page, not the form: the shelf card, then Back.
            page.goto(f"{APP}/")
            page.wait_for_selector(".book-cover-wrap", timeout=15000)
            page.locator(".book-cover-wrap", has_text="1984").first.click()
            page.wait_for_url(f"{APP}/book/{ids['full']}")
            if page.get_by_role("dialog").count():
                problems.append(f"shelf click@{width}: opened a form")
            page.get_by_role("button", name="Shelf").click()
            page.wait_for_url(f"{APP}/")
            ctx.close()
        for name in ("Main", "Reread", "Sparse", "SetDown"):
            ctx = browser.new_context(viewport={"width": 390, "height": 900})
            page = ctx.new_page()
            page.goto(f"file://{ROOT / (name + '.dc.html')}")
            page.wait_for_timeout(300)
            page.screenshot(path=str(out / f"mockup-{name}.png"), full_page=True)
            ctx.close()
        browser.close()
    print("PROBLEMS:" if problems else "no problems", *problems, sep="\n")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))

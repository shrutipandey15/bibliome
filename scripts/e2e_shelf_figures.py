"""End-to-end: every page prints the same "books read" and "average intensity".

Fix brief #1/#2. Seeds a shelf shaped like the one the brief was written
against — finished books with feelings (several at 10/10), finished books with
none, a book set down with no reason, one being read, and a To Read pile — then
drives the real UI and reads each place the two figures appear:

    nav badge · shelf header · stats row · DNA "The read" · DNA card · Patterns · /me

and asserts they all agree with each other and with the definition
(app/services/shelf_figures.py).

Needs the app running locally — API on :8000 against a THROWAWAY database, Vite
on :3000 — and Playwright (`pip install playwright`; a Chromium it can launch,
or CHROMIUM=/path/to/chrome).

    python scripts/e2e_shelf_figures.py            # desktop and 390px phone
"""

import os
import re
import sys
import time
import uuid

import httpx
from playwright.sync_api import sync_playwright

API = os.environ.get("API", "http://127.0.0.1:8000/api")
WEB = os.environ.get("WEB", "http://127.0.0.1:3000")

TAGGED = [10, 10, 10, 10, 10, 10, 10, 10, 9, 9, 8, 8, 7, 7, 6, 4]   # eight 10s
FEELINGS = ["grief", "thrill", "desire", "swoon", "shock", "longing", "awe", "catharsis",
            "comfort", "attachment", "dread", "recognition", "joy", "insight", "hope", "haunted"]


def seed() -> tuple[str, str, int, float]:
    user = f"e2e{uuid.uuid4().hex[:8]}"
    email, password = f"{user}@example.com", "hunter2pass"
    c = httpx.Client(timeout=30)
    c.post(f"{API}/auth/register", json={"email": email, "username": user, "password": password}).raise_for_status()
    tok = c.post(f"{API}/auth/login", json={"email": email, "password": password}).json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}

    def post(body, path="/entries"):
        # The API's own write limit applies here too (60/min): wait it out.
        for _ in range(5):
            r = c.post(f"{API}{path}", headers=h, json=body)
            if r.status_code != 429:
                break
            time.sleep(int(r.headers.get("Retry-After", "10")))
        r.raise_for_status()

    for i, (s, f) in enumerate(zip(TAGGED, FEELINGS)):
        post({"title": f"Tagged {i}", "status": "finished", "finished_at": f"2026-{8 + i // 6:02d}-{1 + i:02d}",
              "intensity": s, "emotions": [{"emotion_id": f, "strength": s}]})
    for i in range(7):
        post({"title": f"Untagged {i}", "status": "finished", "intensity": 5, "emotions": []})
    post({"title": "Being read", "status": "reading", "emotions": [{"emotion_id": "comfort", "strength": 6}]})
    post({"title": "Set down", "status": "abandoned", "emotions": []})
    for i in range(14):
        post({"title": f"Someday {i}"}, "/entries/tbr")

    rated = TAGGED + [6]
    books_read = len(TAGGED) + 7 + 1 + 1
    n = len(rated)
    avg = ((20 * sum(rated) + n) // (2 * n)) / 10         # shelf_figures.mean_to_tenth
    return email, password, books_read, avg


def read_figures(page, width: int) -> dict:
    got = {}
    page.goto(WEB + "/")
    page.wait_for_load_state("networkidle")
    got["nav badge"] = page.locator(".rr-tab-count").first.inner_text()
    got["shelf header"] = re.search(r"(\d+) books? in", page.locator(".rr-hero h1").inner_text(), re.I).group(1)
    strip = page.locator(".rr-statstrip").inner_text()
    got["stats row: volumes"] = re.search(r"VOLUMES\s+(\d+)", strip, re.I).group(1)
    got["stats row: avg"] = re.search(r"AVG INTENSITY\s+([\d.]+)", strip, re.I).group(1)

    page.goto(WEB + "/dna")                                 # #22: a real link now
    page.wait_for_selector(".dna-runhead")
    page.wait_for_function("/avg intensity/i.test(document.querySelector('.dna-runhead').textContent)")
    head = page.locator(".dna-runhead").inner_text()
    got["DNA the read"] = re.search(r"(\d+) volumes?", head, re.I).group(1)
    got["DNA the read: avg"] = re.search(r"avg intensity ([\d.]+)", head, re.I).group(1)
    got["DNA card"] = re.search(r"(\d+) BOOKS?", page.locator(".dnacard-head").first.inner_text(), re.I).group(1)
    page.locator("button.dna-tabnav-btn:has-text('The patterns')").click()
    page.wait_for_selector(".st-ledger-count")
    got["Patterns"] = page.locator(".st-ledger-count").first.inner_text().split("/")[1]

    page.goto(WEB + "/me")
    page.wait_for_selector(".pf-mast-figures")
    figs = dict(zip((t.lower() for t in page.locator(".pf-figure-label").all_inner_texts()),
                    page.locator(".pf-figure-n").all_inner_texts()))
    got["/me volumes"] = figs.get("volumes")
    got["/me avg"] = figs.get("avg intensity")
    return got


def main() -> int:
    email, password, books_read, avg = seed()
    print(f"seeded: {books_read} books read, avg {avg}")
    failures = 0
    with sync_playwright() as p:
        kw = {"executable_path": os.environ["CHROMIUM"]} if os.environ.get("CHROMIUM") else {}
        browser = p.chromium.launch(**kw)
        for width in (1280, 390):
            ctx = browser.new_context(viewport={"width": width, "height": 900 if width > 640 else 844})
            page = ctx.new_page()
            page.goto(WEB + "/login")
            page.fill('input[type="email"]', email)
            page.fill('input[type="password"]', password)
            page.locator('button[type="submit"]').click()
            page.wait_for_selector(".rr-header")             # signed in
            # Not this check's business: the one-time "what do you read for?" ask.
            page.evaluate("localStorage.setItem('bibliome_readfor_asked', '1')")
            got = read_figures(page, width)
            for where, value in got.items():
                want = f"{avg:.1f}" if "avg" in where else str(books_read)
                ok = value is not None and value.strip() == want
                failures += not ok
                print(f"  {width:>4}px  {'ok ' if ok else 'BAD'}  {where:<22} {value!r}  (want {want})")
            ctx.close()
        browser.close()
    print("all surfaces agree" if not failures else f"{failures} surface(s) disagree")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

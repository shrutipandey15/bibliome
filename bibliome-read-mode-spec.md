# Bibliome: book page (read mode) spec

**Goal:** tapping a book on the shelf opens a calm, read-only page that shows everything the reader recorded about that book. Today the tap opens the edit form, so reading back what you felt means opening a form, where one stray click can change the entry. Editing moves behind an Edit button.

**The design:** four phone-width (390px) mockups, attached as `Main.dc.html`, `Reread.dc.html`, `Sparse.dc.html` and `SetDown.dc.html`. They're HTML with inline styles. Treat them as the visual source of truth for layout, sizes and colours. They run in a design tool, so ignore `<x-dc>`, `<helmet>`, `support.js` and the `DCLogic` script; read the markup and inline styles only.
- `Main`: a full entry (1984).
- `Reread`: a book read twice (The Hero of Ages; Read 2 is example data).
- `Sparse`: an entry with little filled in (The Family Upstairs).
- `SetDown`: a book the reader gave up on, with no feelings logged.

## Ground rules
- Work on a new branch off main in each repo you touch. Leave everything uncommitted; Shruti commits and pushes.
- **Plan first, then build.** Before writing code, send back a short plan: the data model changes, the migrations, the API shape, the component tree, and anything in this spec you think is wrong or missing. Wait for a go.
- Free/open-source dependencies only. No new paid services.
- No shortcuts: no hidden symptoms, no skipped tests, no TODO in place of a feature. If something can't be done properly, stop and say so.
- Don't touch production data. Migrations must be tested on a copy, and each one must say whether it can be undone.
- Section 9 lists decisions that need Shruti. Don't guess on those; implement the recommended option only once she confirms.

## 1. Scope

**In scope:**
- A read-mode page for every shelf entry: finished, reading, paused, set down, and To Read.
- A real link between an Echo and the shelf entry it's about.
- Rereads stored as separate reads of the same entry, with the "How it hit differently" comparison.
- All the empty states shown in the mockups.

**Out of scope (don't build):**
- Journal entries on this page. The journal is end-to-end encrypted and stays where it is.
- A cross-book "Margins" timeline. The profile page's "From your margins" already covers that.
- Public or shareable versions of this page. It's always private to its owner.
- Comments, mood timelines, or anything else not in the mockups.

## 2. Navigation and routing
- **Route:** `/book/:entryId`, deep-linkable and refresh-safe. Only the entry's owner can open it; anyone else gets 404 (not 403, so entry IDs don't leak).
- **Every way into an entry opens this page, not the edit form:** shelf card (cover and spine views), "In rotation" spines, shelf search results, "Recently shelved" on `/me`, DNA → Moments rows, and an Echo's anchored-book link (owner only).
- **Back** ("‹ Shelf") returns to where the reader came from, keeping scroll position and any active filter, search or sort. With no history (a deep link), it goes to `/`.
- **Edit** (top right, plus the full-width button at the bottom) opens the existing edit form for this entry, or for the selected read on a reread. Saving or cancelling returns to read mode, which shows the new data immediately with no reload. Focus goes back to the Edit button that opened it.
- **Adding a book:** after "shelve it" in Add Book, land on the new entry's read-mode page. This is a change from today's behaviour, so flag in the plan if it conflicts with something (e.g. the DNA toast).

## 3. Page structure (top to bottom)

Sections with nothing to show follow the empty-state rules in section 4. Section labels are small caps in brass.

1. **Top bar.** "‹ Shelf" link on the left, "Edit" outline pill on the right. 1px bottom border.
2. **Header.**
   - Cover at 112×168. Use the real cover if the catalog has one, else the typographic cover the shelf already generates.
   - Title as the page's only `<h1>`.
   - Author.
   - Date line:
     - Finished: "Finished 2 Dec 2026", or "Finished · date not set" if there's no date.
     - Reading: "Started [date]".
     - Paused: "Paused".
     - Set down: "Set down · [month year]".
     - To Read: "On your To Read".
     - Reread entries: "Read twice", "Read 3 times", and so on.
   - Land badge: "Loved it" is a filled brass pill. "Liked it", "Mixed" and "Not for me" are outline pills. "Gave up" is an outline pill on set-down books. No badge if land isn't set.
3. **Read switcher** (reread entries only). A segmented control, one segment per read, newest first and selected by default. Labels like "Read 2 · Jun 2027". Use `role="tablist"`, with each segment a `role="tab"` button at least 44px tall. Switching reads changes sections 4–9 to that read's data.
4. **How it hit differently** (reread entries only, comparing the selected read with the one before it). Rows:
   - `[phrase]  [old] → [new]` for changed intensities
   - `[phrase]  [old] → gone` for feelings that dropped off
   - `[phrase]  new · [n]` for feelings that appeared
   Sort by size of change, biggest first, and show at most 5. Then a one-line italic takeaway built from a template (section 6).
5. **Why you put it down** (set-down entries only). The DNF reason chips, plus "Stopped around [page or %]" if recorded.
6. **What it did to you.** One row per feeling, strongest first. Each row has:
   - the phrase in Playfair 18px, with "n / 10" right-aligned in DM Sans 13px
   - a 6px intensity bar
   - a small "[family phrase] · [slug]" line underneath (e.g. "it opened my eyes · insight")
   Bar colour is the feeling's colour, run through the readable-shade helper from fix #18.
7. **The line that lives in your head.**
   - Playfair italic 34px between top and bottom rules, shown as given, wrapped in curly quotes.
   - Over 120 characters: drop to 24px. Over 300: 20px.
   - On a reread, show the selected read's line. If it has none, show the most recent earlier line with a small "Saved on Read N" label.
8. **Your notes.**
   - Playfair 17px, line-height 1.65, as real paragraphs split on blank lines, single newlines kept.
   - No text box, no truncation, no "read more".
   - Emoji render as typed.
9. **What you said in public.** The reader's own Echoes linked to this entry, newest first. Each card shows:
   - the Echo text
   - its feeling tags, as outline pills in each feeling's readable shade
   - "Echo · [date] · [reply count or 'no replies']", plus " · Read N" on rereads
   Tapping a card opens that Echo on the Echoes page.
10. **Firsts this book gave you.** One line per "A first" moment attached to this entry (and read), e.g. "✦ Your first 'it changed how I think'". Hidden entirely when there are none.
11. **Bottom actions.**
   - Usually: "Edit this entry", a full-width outline pill (on rereads: "Edit Read N").
   - Set-down books: a filled brass "Pick it back up" button first, then the outline Edit button.

## 4. Empty and special states

| Section | When empty | Show |
| --- | --- | --- |
| What it did to you | No feelings logged | Italic muted: "You didn't log a feeling. It isn't counted in your DNA." plus a link "Add how it left you →", which opens the edit form scrolled to feelings. |
| The line | No line | A smaller italic muted line: "No line stayed with you this time." plus "Add one if it comes back →". Keep the rules above and below. |
| Your notes | No notes | Italic muted "Nothing written." plus "Write a note →". |
| What you said in public | No linked Echoes | A dashed-border card: "You haven't echoed this one." plus "Write an Echo →", which opens the Echo composer anchored to this entry. |
| Firsts | None | Hide the section. |
| Date | Missing | "Finished · date not set". Never invent a date. |
| Land | Not set | No badge. |

**To Read entries:** the header is "On your To Read", with no feelings, line, notes or firsts sections. One main button, "Start reading", sets the status to Reading. Edit stays available. Never show an intensity, matching the fix for #36.

**Reading or paused entries:** show whatever has been recorded so far using the same rules, with "Finish it" as the main button. It opens the existing Finish (three-beat) flow.

## 5. Data and API

### 5a. Read-view endpoint
`GET /api/entries/{id}/view` returns everything the page needs in one call. Owner only; anyone else gets 404. Suggested shape (adjust in your plan):
```
{
  entry: { id, title, author, cover_url, typographic_cover, status, dnf_reason[], stopped_at },
  reads: [ { read_number, started_at, finished_at, land, feelings:[{slug, phrase, family_phrase, intensity}], line, notes } ],   // newest first
  selected_read: 2,
  diff: { from_read, to_read, rows:[{slug, phrase, from, to, kind:"changed|gone|new"}], takeaway } | null,
  echoes: [ { id, text, tags[], created_at, reply_count, read_number } ],
  firsts: [ { slug, phrase, read_number, occurred_at } ]
}
```
Use the shared figures module from fix #2 for anything numeric. Don't recompute intensities here.

### 5b. Echo ↔ entry link
- Add a nullable `entry_id` foreign key on echoes (`ON DELETE SET NULL`, so deleting an entry never deletes a public Echo).
- The composer sets `entry_id` when the anchored book matches one of the author's own shelf entries. Offer the reader's own shelf books first in the composer's title field.
- Backfill existing Echoes by matching the author's own entries on normalised title + author (case, accents and leading article ignored). Leave anything ambiguous unlinked and log it.
- Read mode shows only the owner's Echoes. Other readers' Echoes about the same book never appear here.

### 5c. Reads
- Introduce reads as their own records: `entry_reads` (`entry_id`, `read_number`, `started_at`, `finished_at`, `land`, `line`, `notes`, `created_at`), with per-read feelings in a child table. Migrate every existing entry's current data into Read 1. That migration must be reversible.
- The existing "Reread" status starts a new read: Read N+1, status Reading, and Read N is untouched. Editing changes only the selected read.
- Which reads count toward DNA, seasons, eras and firsts is a decision for Shruti (section 9). Implement it behind one function so it's easy to change.
- Firsts attach to the read they happened in. Fix #33's ordering guarantee must hold across reads.

### 5d. Set down
- If there's no field for where the reader stopped, add an optional `stopped_at` (free text, e.g. "p. 140" or "35%") to the set-down flow. It's optional, so never block on it.
- "Pick it back up" resumes the same read (status back to Reading). It doesn't create a new read.

## 6. "How it hit differently" takeaway
Build it from rules, not freeform generation, so it's predictable and testable:
- Biggest drop (gone, or down 3 or more) plus biggest rise (new, or up 3 or more): "The [drop noun] is gone. The [rise noun] grew." Use "faded" instead of "is gone" for a drop that isn't to zero.
- Only a rise: "[Rise noun] grew this time."
- Only a drop: "The [drop noun] faded."
- No changes of 3 or more: "It hit you the same way twice."

Keep the noun per feeling in one map, e.g. shock → "shock", awe → "wonder", heartbreak → "heartbreak", tension → "dread", catharsis → "release". Send the full map in the plan for Shruti to check, because the wording is part of Bibliome's voice.

## 7. Visual spec (match the mockups)

**Colours:**
- Background `#0f0d0a`. Card background `#1a1610`.
- Rules and borders `#2a241c`. Dashed empty-state border `#3a3226`.
- Primary text `#f5ede0` and `#efe6d8`. Body `#e6dccd`.
- Secondary `#c9bba6`. Muted `#b3a48e`. Every text colour must pass 4.5:1 on its background; recheck in the Vellum (light) theme.
- Brass `#c49a6c` for section labels, filled badges and the main button. Brass text on dark `#e0bd92`. Text on brass `#1a140c`.

**Type:**
- Playfair Display:
  - title: 600, 34px (28px if over ~14 characters)
  - feeling phrases: 18px
  - quote: italic 34px
  - notes: 17px, line-height 1.65
  - Echo text: 16px
- DM Sans:
  - section labels: 11px, letter-spacing 0.16em, uppercase
  - meta: 12–15px
  - buttons: 14–15px, weight 500–600

**Spacing:**
- Horizontal page padding 20px. Section top padding 32–44px. Gap between feeling rows 16px.
- Cards: 10px radius, 18–20px padding.
- Pills: full radius. Every tappable thing is at least 44px tall.

**Desktop:** not designed separately. Use the same single column, centred, with a max-width of about 680px. The cover grows to 160×240 above 768px. No sidebars.

**Light theme (Vellum):** derive from the existing Vellum tokens. Don't hard-code the dark colours above outside the theme layer.

**Motion:** none beyond the app's existing route transition. No animated bars.

## 8. Accessibility
- One `<h1>` (the title). Section labels are `<h2>`, styled small.
- The read switcher is a real tablist with arrow-key support. Real `<button>` and `<a href>` elements throughout, no clickable divs.
- Intensity bars carry `aria-label="[phrase], [n] out of 10"`. Decorative icons are `aria-hidden`.
- Focus returns to Edit after closing the edit form. The page is fully usable by keyboard and screen reader at 390px and desktop.

## 9. Decisions for Shruti (recommendation first)
1. **Which read counts toward DNA, seasons and eras?** Recommend: the latest finished read counts, earlier reads are kept as history only, and firsts stay where they happened. The alternative is that every read counts, which double-weights rereads.
2. **After "shelve it" in Add Book, land on the new read-mode page?** Recommend yes.
3. **Takeaway noun map:** Shruti approves the wording.
4. **Clicking another reader's Echo anchor link:** recommend it opens the public book info only, never their entry. Confirm there's nothing else it should do.

## 10. Tests
Write each test so it fails before the change.

**Backend:**
- The view endpoint returns only the owner's entry (another user and no user both get 404).
- Payload shape for each entry status.
- Rereads come back newest first, and the selected read's data is correct.
- Diff rows and takeaway: one test per template branch, plus ties and the 5-row cap.
- Echo linking: the composer sets `entry_id`, the backfill matches normalised titles, ambiguous matches stay unlinked, deleting an entry keeps the Echo.
- Reads migration up and down on seeded data with no loss. The "Reread" status creates Read N+1 without touching Read N.
- Firsts attach to the right read, and editing one read doesn't move another read's firsts.

**Frontend:**
- Every entry point opens read mode.
- Back restores scroll, filter and sort.
- Edit opens the right read, and save or cancel returns to updated read mode with focus on Edit.
- Each empty state renders exactly as in section 4, including no firsts section when empty.
- To Read never shows an intensity.
- Quote font steps at 120 and 300 characters.
- Notes keep paragraphs and newlines.
- The read switcher works by keyboard.
- Contrast passes in both themes.

**End to end:** seed one entry per mockup (full, reread, sparse, set down) and check each against its mockup at 390px and 1280px, with no sideways scrolling.

## 11. What to send back
1. **Before building:** the plan (data model, migrations, API, components), anything you'd change in this spec, and answers needed for section 9.
2. **After building:**
   - what was built against each section of this spec
   - files changed
   - migrations, with what each does and whether it can be undone
   - test results (backend, frontend, e2e; skip count unchanged)
   - screenshots of the four seeded entries at 390px and 1280px next to the mockups
   - anything you deviated from, and why

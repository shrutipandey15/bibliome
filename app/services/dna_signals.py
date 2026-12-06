"""DNA signals — the math behind the mirror (Phase 7, B7.2/B7.3).

Pure functions over a normalized list of ``EntrySig``. No DB access, no I/O.

The one rule everything here serves: a signal is only worth computing if it can
say something that could NOT be true of a different reader. Every function is
gated by a minimum book count below which its output would be noise dressed as
truth (see ``GATES``) — the caller enforces the gates, these functions just
compute.

Two profiles always exist side by side (B7.3):
  - enduring: unweighted, all-time — who you've been.
  - current:  exponentially recency-weighted — who you've been lately.
The gap between them (drift) is the product.
"""

import math
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone

from app.services.dna_engine import DISCERNING_READER, PERSONALITY_TYPES
# Defined with the shelf figures, which every surface shares (fix brief #2).
from app.services.shelf_figures import OPENED_STATUSES, reading_figures  # noqa: F401
from app.utils.emotions import EMOTIONS, LEGACY_VERDICT_MAP, VALID_SLUGS, canonicalize

# ── Tunable constants (Part 4 / §11) ──
HALF_LIFE_DAYS = 120          # a book's emotional weight halves every ~4 months
# Raised from 0.15 alongside one-entry-one-vote, in the same commit and for the
# same reason. Splitting an entry's weight across its tags moves the frequency
# vectors further apart — the recency decay and the tag-count divisor compound
# instead of cancelling — so `drift` rises across the whole population. Left at
# 0.15 the patch would have roughly doubled how often we snapshot and how often
# we send `dna_shifted`: a notification-spam regression bought with an archetype
# fix. That is why the two changes ship in one commit.
#
# Calibrated against the expression this constant actually gates —
# `drift(prev_snapshot["current_vector"], current)` in dna_service, NOT the
# enduring-vs-current gap. Those two have different distributions and calibrate
# to different numbers; only the former decides whether anyone gets notified.
#
# Measured, not guessed: `python -m scripts.dna_bias_probe`. The absolute crossing
# rate is highly sensitive to the shelf model (2%-12% depending on assumed
# tag-count spread), but the pick that restores the pre-patch rate sits at
# 0.175-0.185 across every spread and seed tried. Re-run that probe before
# changing this.
#
# v3 (21 feelings): re-run on the v3 bundles, the snapshot-shape picks span
# 0.155-0.175 (0.165 at the default keep=0.75 and on both extra seeds). More
# dimensions spread each reader thinner, so the same real change moves `drift`
# less; left at 0.18, genuine shifts would go unannounced.
DRIFT_SNAPSHOT_THRESHOLD = 0.165
MONTHLY_CADENCE_DAYS = 30
MIN_BOOKS_FOR_DNA = 5
# Below this many books carrying a tag, its average intensity is one reader's mood
# on a Tuesday, not a preference — stated_vs_revealed refuses to compare on it.
MIN_BOOKS_PER_CLAIM = 3

_LN2 = math.log(2)
_ALL_SLUGS = [e["slug"] for e in EMOTIONS]              # canonical declaration order
_MAX_ENTROPY = math.log2(len(_ALL_SLUGS))               # log2(vocabulary size)

# Minimum book count below which each insight is NOT computed and NOT shown.
# This is statistical validity, not artificial scarcity (B7.6).
GATES: dict[str, int] = {
    "frequency": 5,
    "intensity": 5,
    "intensity_signature": 8,
    "range": 8,
    "blind_spot": 10,
    "pairing": 15,
    "contradiction": 10,
    "drift": 15,
    "abandonment": 10,
    # Counted in STATED REASONS, not books — see GATE_POPULATION in dna_insights.
    "dnf_reason": 3,
    "arc": 5,
    "seasonality": 25,
}


@dataclass
class EntrySig:
    """The minimal slice of an emotion source the signal math needs.

    Usually a book entry. Since the journal landed it can also be a named day:
    journal emotions are just another emotion source, so they arrive in this same
    shape rather than through a parallel pipeline. ``source`` is what lets the
    caller keep book-specific claims ("you've logged N books", rating style,
    abandonment) about books alone while the emotion vectors span both.
    """
    emotions: list[str]          # canonical, deduped
    # None exactly when ``emotions`` is empty: an untagged book has no intensity
    # (entry_service.entry_intensity), and nothing may average it in as a 5.
    intensity: int | None
    ts: datetime                 # finished_at (fallback created_at), tz-aware
    # want_to_read | reading | finished | abandoned | paused | reread
    # (migration 022 widened the check constraint to these six)
    status: str
    arc_start: str | None = None
    arc_end: str | None = None
    source: str = "book"         # book | journal
    # bored | too_much | badly_written | wrong_time | lost_me | drifted, or None.
    # Only meaningful when status == "abandoned". Lets the abandonment insight say
    # WHY a book was put down, which is a far stronger sentence than naming the
    # emotion that correlates with stopping.
    dnf_reason: str | None = None
    # loved | liked | mixed | not_for_me, or None. Old "read again" answers are
    # mapped forward on the way in (yes→liked, no→not_for_me, not_sure→mixed).
    # Feeds the Discerning Reader, which is assigned from verdicts, not feelings.
    verdict: str | None = None
    # Which entry this came from, and its title. Only the "aliveness" layer reads
    # them: the echo has to find the book that was just saved, and a moment
    # ("a first: it gave me butterflies") is dated and named by its book.
    entry_id: str | None = None
    title: str | None = None
    # When the entry was logged. Breaks ties between books read on the same day,
    # so they keep the order the reader logged them in (_order_key).
    logged: datetime | None = None
    # Whether `ts` is a real read date (a finish date, or a journal day) rather
    # than the logging-time fallback. A moment is only dated when it is (#8).
    dated: bool = True


def _canon_list(raw) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for e in raw or []:
        c = canonicalize(e)
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


def entry_sig(raw: dict) -> EntrySig:
    """Build an EntrySig from a loader dict, canonicalizing on the way in
    (Part 4 discipline — legacy slugs still count)."""
    ts = raw.get("ts")
    dated = True
    if ts is None:
        fin = raw.get("finished_at")
        created = raw.get("created_at")
        if fin is not None:
            ts = datetime.combine(fin, datetime.min.time(), tzinfo=timezone.utc)
        else:
            ts = created or datetime.now(timezone.utc)
            dated = False
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    emotions = _canon_list(raw.get("emotions"))
    raw_intensity = raw.get("intensity")
    return EntrySig(
        emotions=emotions,
        # A book whose only tags are retired canonicalizes to no feelings, and
        # then carries no intensity either — same as a book never tagged.
        intensity=int(raw_intensity) if emotions and raw_intensity is not None else None,
        ts=ts,
        status=raw.get("status", "finished") or "finished",
        arc_start=canonicalize(raw["arc_start"]) if raw.get("arc_start") else None,
        arc_end=canonicalize(raw["arc_end"]) if raw.get("arc_end") else None,
        source=raw.get("source") or "book",
        dnf_reason=raw.get("dnf_reason"),
        verdict=LEGACY_VERDICT_MAP.get(raw.get("verdict"), raw.get("verdict")),
        entry_id=str(raw["id"]) if raw.get("id") is not None else None,
        title=raw.get("title"),
        logged=_aware(raw.get("created_at")),
        dated=dated,
    )


def _aware(ts: datetime | None) -> datetime | None:
    if ts is not None and ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts


# ── Recency weighting (B7.3) ──

def recency_weight(age_days: float, half_life: float | None = None) -> float:
    return math.exp(-_LN2 * max(age_days, 0.0) / (half_life or HALF_LIFE_DAYS))


# How much a book's feelings count toward the archetype, by "how did it land?"
# (fix brief #5). A book that didn't land still made the reader feel things, but
# those feelings are not where their reading lives: "mixed" votes at half weight
# and "not for me" not at all. Loved, liked and no answer count in full. Only
# the archetype vote (climate, season) uses this; the displayed vectors, the
# portrait and every count still see every tagged book.
VERDICT_VOTE = {"mixed": 0.5, "not_for_me": 0.0}


def vote_weight(sig: "EntrySig") -> float:
    return VERDICT_VOTE.get(sig.verdict, 1.0)


def frequency_vector(
    sigs: list[EntrySig], *, weighted: bool, intensity_weighted: bool = False,
    now: datetime | None = None, half_life: float | None = None, votes: bool = False,
) -> dict[str, float]:
    """An emotion vector over the full canonical vocabulary, normalized to sum 1.0 (all-zero if no tags).

    weighted=False → enduring (each tagged entry contributes 1, split across its tags).
    weighted=True  → current (that contribution scaled by exp-decay on the entry's age).

    intensity_weighted=True additionally scales each entry by
    ``intensity / mean_intensity`` — a 9-rated book pulls ~1.6x a 6-rated one, a
    3-rated book ~0.5x. Per-reader mean, so a reader who rates everything 8 is not
    inflated. Used ONLY for the archetype score (dna_insights.build_dna,
    dna_service, dna_real_audit) — "which books hit you, not just which you read
    most". drift, entropy and the displayed `profiles.current` stay on the plain
    vector so their calibration is untouched.

    ONE ENTRY, ONE VOTE. Each entry's weight is divided by the number of tags it
    carries rather than repeated per tag. Without this a book tagged five emotions
    outvotes five books tagged one, and the books people multi-tag are the ones
    that hit hardest — so the vector drifted toward whatever the reader felt most
    intensely rather than what they read most. On simulated shelves this alone cut
    the archetype win-share spread from 27x to 11x and the exact-tie rate from 5.7%
    to 0.9%.

    votes=True additionally scales each entry by `vote_weight` (VERDICT_VOTE):
    the archetype vote, not the picture of what was felt.
    """
    now = now or datetime.now(timezone.utc)
    tagged = [s for s in sigs if s.emotions]
    mean_int = (sum(s.intensity for s in tagged) / len(tagged)) if tagged else 1.0
    vec = {s: 0.0 for s in _ALL_SLUGS}
    for sig in tagged:
        w = recency_weight((now - sig.ts).days, half_life) if weighted else 1.0
        if intensity_weighted and mean_int > 0:
            w *= sig.intensity / mean_int
        if votes:
            w *= vote_weight(sig)
        w /= len(sig.emotions)
        for e in sig.emotions:
            vec[e] += w
    total = sum(vec.values())
    if total > 0:
        for s in vec:
            vec[s] /= total
    return vec


def cosine(a: dict[str, float], b: dict[str, float]) -> float:
    # .get: a vector stored before the vocabulary grew lacks the newer slugs.
    dot = sum(a.get(s, 0.0) * b.get(s, 0.0) for s in _ALL_SLUGS)
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


def drift(enduring: dict[str, float], current: dict[str, float]) -> float:
    """1 - cosine. 0 = unchanged, →1 = the reader has moved (B7.3)."""
    return round(1.0 - cosine(enduring, current), 4)


# ── Signals ──

def intensity_signature(sigs: list[EntrySig]) -> dict:
    """Are they an 8-or-nothing reader or a careful 6–7 rater? (B7.2)

    Rated books only — the gate counts books with a feeling, and an untagged
    book has no rating to read a style from."""
    xs = [s.intensity for s in sigs if s.intensity is not None]
    n = len(xs)
    if not n:
        return {"mean": 0.0, "variance": 0.0, "skew": 0.0, "share_high": 0.0,
                "band_lo": 0, "band_hi": 1}
    mean = sum(xs) / n
    var = sum((x - mean) ** 2 for x in xs) / n
    std = math.sqrt(var)
    skew = (sum((x - mean) ** 3 for x in xs) / n) / (std ** 3) if std > 0 else 0.0
    share_high = sum(1 for x in xs if x >= 8) / n
    # The modal 2-point band, for the "careful rater" variant.
    band_counts = Counter((x // 2) * 2 for x in xs)
    band_lo = band_counts.most_common(1)[0][0]
    return {
        "mean": round(mean, 2),
        "variance": round(var, 2),
        "skew": round(skew, 2),
        "share_high": round(share_high, 3),
        "band_lo": band_lo,
        "band_hi": band_lo + 1,
    }


def range_entropy(sigs: list[EntrySig]) -> dict:
    """How wide do they reach? Normalized Shannon entropy 0..1 + distinct count."""
    freq = frequency_vector(sigs, weighted=False)
    ent = 0.0
    for p in freq.values():
        if p > 0:
            ent -= p * math.log2(p)
    distinct = sum(1 for p in freq.values() if p > 0)
    return {"entropy": round(ent / _MAX_ENTROPY, 3) if _MAX_ENTROPY else 0.0,
            "distinct": distinct}


def blind_spots(sigs: list[EntrySig]) -> list[str]:
    """Canonical emotions this reader has NEVER tagged, most surprising absence first.

    Ranked by the emotion's rate in ``BASELINE_VECTOR`` — how often readers in
    general reach for it — because that is what makes an absence a finding. Never
    tagging Awe (the most common tag) says something about this reader; never
    tagging Nostalgia (the rarest) says almost nothing, and saying it anyway is how
    the mirror ends up sounding like a horoscope.

    Previously this returned declaration order and the template took ``[0]``, so a
    reader missing devastation, grief and joy was told "devastation" — always,
    because devastation is first in ``EMOTIONS``. That is the archetype tie-break
    bug one layer up: a real ranking question silently answered by list position.

    Ties break on declaration order, via a stable sort, so the output is
    deterministic without being decided by it.
    """
    tagged: set[str] = set()
    for s in sigs:
        tagged.update(s.emotions)
    never = [slug for slug in _ALL_SLUGS if slug not in tagged]
    return sorted(never, key=lambda slug: -BASELINE_VECTOR.get(slug, 0.0))


def co_occurrence(sigs: list[EntrySig]) -> Counter:
    """Which emotions arrive together for THIS reader (deduped per book)."""
    pairs: Counter = Counter()
    for s in sigs:
        emos = sorted(set(s.emotions))
        for i in range(len(emos)):
            for j in range(i + 1, len(emos)):
                pairs[(emos[i], emos[j])] += 1
    return pairs


def _stated_vs_revealed_one(
    sigs: list[EntrySig], stated: str, also_stated: set[str] | None = None
) -> dict:
    """The verdict for a single stated emotion. See ``stated_vs_revealed``.

    ``also_stated`` is the reader's OTHER stated emotions, which are excluded from
    the comparison entirely. This is stated vs *revealed*: a reader who said
    "comfort and tenderness" and rates comfort higher has not been caught out by
    their shelf — both answers were theirs. Letting one stated emotion play
    challenger to the other manufactures a contradiction out of the reader
    agreeing with themselves.
    """
    also_stated = also_stated or set()

    def books_disjoint(slug: str, against: str) -> list[int]:
        return [s.intensity for s in sigs
                if slug in s.emotions and against not in s.emotions]

    def avg_intensity_disjoint(slug: str, against: str) -> float | None:
        # Disjoint on purpose. Intensity is one slider per *book*, so a book tagged
        # both comfort and devastation contributes the identical value to both
        # averages — any gap measured across overlapping sets is manufactured by
        # tagging habits, not felt by the reader. Compare only books carrying one
        # tag and not the other, and require enough of them that a single outlier
        # can't call someone's stated preference a lie.
        xs = [s.intensity for s in sigs
              if slug in s.emotions and against not in s.emotions]
        return sum(xs) / len(xs) if len(xs) >= MIN_BOOKS_PER_CLAIM else None

    # Revealed top by frequency (what they actually reach for), excluding
    # everything the reader already told us about.
    excluded = {stated} | also_stated
    freq = frequency_vector(sigs, weighted=False)
    ranked = sorted(((s, f) for s, f in freq.items() if s not in excluded and f > 0),
                    key=lambda kv: kv[1], reverse=True)
    revealed_top = ranked[0][0] if ranked else None

    # The intensity gap: the strongest challenger vs. the stated one, each averaged
    # over the books the other tag doesn't touch. Both sides are recomputed per
    # candidate because which books are excluded depends on which pair is being
    # compared. A candidate that can't clear MIN_BOOKS_PER_CLAIM on BOTH sides is
    # not comparable and is skipped — the same floor for every verdict.
    revealed_hi, delta, evidence = None, None, None
    for slug, _ in ranked:
        theirs = books_disjoint(slug, stated)
        ours = books_disjoint(stated, slug)
        if len(theirs) < MIN_BOOKS_PER_CLAIM or len(ours) < MIN_BOOKS_PER_CLAIM:
            continue
        theirs_avg = sum(theirs) / len(theirs)
        ours_avg = sum(ours) / len(ours)
        gap = round(theirs_avg - ours_avg, 1)
        # Keep the LARGEST gap: it is simultaneously the strongest case against the
        # reader's claim and, when negative, the narrowest margin their claim
        # survives by. One number answers both questions.
        if delta is None or gap > delta:
            revealed_hi, delta = slug, gap
            evidence = {
                "stated": {"emotion": stated, "books": len(ours),
                           "avg": round(ours_avg, 1)},
                "compared": {"emotion": slug, "books": len(theirs),
                             "avg": round(theirs_avg, 1)},
            }

    # Three outcomes, one threshold, symmetric about zero. `confirmed` is not a
    # compliment and carries no praise language: it is the same measurement as
    # `contradicted` with the sign the other way, and it is reported because a
    # signal that can only ever accuse is a search for gaps, not a measurement.
    if delta is None:
        verdict, reason = "inconclusive", "too_few_books"
    elif delta > 0.5:
        verdict, reason = "contradicted", None
    elif delta < -0.5:
        # The largest gap is still under -0.5, so EVERY comparable emotion is:
        # the stated one out-rates all of them, not merely the closest.
        verdict, reason = "confirmed", None
    else:
        verdict, reason = "inconclusive", "dead_heat"

    # Raw book counts behind the frequency ranking. `revealed_top` is a RANK, and a
    # rank ties silently: with 12 books each, "you reach for devastation more often"
    # is simply false. Any copy making a frequency claim has to compare these.
    def n_books(slug: str | None) -> int:
        return sum(1 for s in sigs if slug and slug in s.emotions)

    return {"stated": stated, "revealed_top": revealed_top,
            "revealed_hi": revealed_hi, "delta": delta, "disjoint": True,
            "min_books": MIN_BOOKS_PER_CLAIM,
            "verdict": verdict, "reason": reason, "evidence": evidence,
            "stated_books": n_books(stated),
            "revealed_top_books": n_books(revealed_top)}


def stated_vs_revealed(sigs: list[EntrySig], reads_for: list[str] | None) -> dict | None:
    """The gold: what they SAID measured against what their shelf shows (B7.1).

    Returns one of three verdicts, all carrying the same evidence:
      - ``contradicted``  the top non-stated emotion out-rates the stated one by >0.5
      - ``confirmed``     the stated emotion out-rates EVERY comparable one by >0.5
      - ``inconclusive``  neither leads by >0.5, or nothing was comparable

    ``None`` is returned only when the reader never told us what they read for.
    ``inconclusive`` is a real result and must stay distinguishable from silence.

    This used to return a gap only when one existed against the reader, which made
    it a search for gaps rather than a measurement: it could accuse and it could
    say nothing, and being right about yourself was indistinguishable from never
    having been asked.

    ``reads_for`` allows two emotions and both are scored. Collecting a second
    answer and then dropping it is exactly the kind of thing this project refuses
    to do.
    """
    stated_slugs = _canon_list(reads_for)
    if not stated_slugs:
        return None

    all_stated = set(stated_slugs)
    results = [_stated_vs_revealed_one(sigs, s, all_stated - {s}) for s in stated_slugs]
    # A decisive verdict outranks an inconclusive one; between two decisive ones,
    # the larger gap wins IN EITHER DIRECTION. Ranking by the signed gap would mean
    # a reader who was right about one claim and wrong about the other always heard
    # the accusation — the same bias this function just removed, one layer up.
    return max(
        results,
        key=lambda r: (r["verdict"] != "inconclusive", abs(r["delta"] or 0.0)),
    )


# Books that were opened — the boundary for EVERY claim DNA makes about books,
# applied once in `build_dna`, not per-signal.
#
# `want_to_read` is excluded: a book on the pile was never started, so it carries
# no reading. It has no emotions, so it was always a no-op for the emotion
# vectors — but it does carry a placeholder `intensity`, and it is still a row,
# so leaving it in silently corrupted the two signals that count rows and average
# intensity: `book_count` ("you've logged 26 books" when six were read) and
# `intensity_signature` (a shelf of 5s drags an 8-or-nothing reader down to a
# "careful 4–5 rater"). Both are supposed to be sentences the reader can check
# against their own shelf by hand, and neither was.
#
# `paused` COUNTS AS ABANDONED in `abandonment()`. A paused book is one the reader
# stopped reading; the distinction between "paused" and "abandoned" is largely how
# generous the reader feels about their own intentions at the moment they tap it,
# and treating it as a finish would make the rate an undercount. `reading` also
# counts in the denominator but not as abandoned — it is genuinely in progress.
_OPENED_STATUSES = OPENED_STATUSES  # legacy private alias
_DNF_STATUSES = frozenset({"abandoned", "paused"})


def opened_only(sigs: list[EntrySig]) -> list[EntrySig]:
    """Book sigs the reader actually opened. The gate for book claims."""
    return [s for s in sigs if s.status in OPENED_STATUSES]



def dnf_reasons(sigs: list[EntrySig]) -> dict | None:
    """Why this reader puts books down — the reasons themselves, tallied (B2.3/#4).

    Distinct from `abandonment()`, which asks which EMOTION correlates with not
    finishing and only speaks when such an emotion exists. A reader can have a
    perfectly clear pattern in their stated reasons — five books abandoned out of
    boredom — while no emotion correlates at all, and until now that reader was
    told nothing, despite having answered the question every time.

    Counts only books with a stated reason, and reports that count as its own
    denominator: "5 of the 7 you put down" is checkable, "5 of your books" is not.
    Returns None below three stated reasons — under that, a tally is an anecdote.
    """
    dnf = [s for s in sigs if s.status in _DNF_STATUSES]
    stated = [s for s in dnf if s.dnf_reason]
    if len(stated) < 3:
        return None

    counts = Counter(s.dnf_reason for s in stated)
    ranked = counts.most_common()
    top_reason, top_books = ranked[0]
    return {
        # Descending, so copy can read the first one or list them all.
        "counts": [{"reason": r, "books": n} for r, n in ranked],
        "top_reason": top_reason,
        "top_books": top_books,
        "stated": len(stated),
        "dnf_total": len(dnf),
        # Does one reason account for the whole pile? Changes the sentence from a
        # breakdown into a much stronger single claim.
        "unanimous": len(ranked) == 1,
        "share": round(top_books / len(stated), 2),
    }


# Books put down (abandoned or paused) before abandonment can say anything. Also
# the abandonment gate's second condition (dna_insights.SECOND_GATES).
ABANDONMENT_MIN_DNF = 3


def abandonment(sigs: list[EntrySig]) -> dict | None:
    """Which emotion correlates with NOT finishing (B7.2).

    Matches on the explicit status. Migration 022 widened the status constraint to
    include 'abandoned' and 'paused' and added a `dnf_reason` column, so the old
    "there is no explicit DNF flag yet" proxy of `status != 'finished'` is simply
    stale — it counted `reread` (a book finished twice!) and `want_to_read` (never
    opened) as abandonments.

    Returns the emotion whose DNF rate most exceeds the reader's overall rate, plus
    the most common stated reason among those books when there is one.
    """
    opened = [s for s in sigs if s.status in _OPENED_STATUSES]
    if not opened:
        return None
    dnf = [s for s in opened if s.status in _DNF_STATUSES]
    if len(dnf) < ABANDONMENT_MIN_DNF:
        return None

    overall_rate = len(dnf) / len(opened)
    best_slug, best_rate = None, overall_rate
    for slug in _ALL_SLUGS:
        tagged = [s for s in opened if slug in s.emotions]
        if len(tagged) < 3:
            continue
        rate = sum(1 for s in tagged if s.status in _DNF_STATUSES) / len(tagged)
        if rate > best_rate:
            best_slug, best_rate = slug, rate
    if best_slug is None:
        return None

    # The reader's own words for why, when they gave them. Only counted on the
    # abandoned books carrying this emotion — that is what the sentence is about.
    reasons = Counter(
        s.dnf_reason for s in dnf
        if best_slug in s.emotions and s.dnf_reason
    )
    top_reason, reason_books = (reasons.most_common(1)[0] if reasons else (None, 0))

    return {
        "emotion": best_slug,
        "fraction": round(best_rate, 2),
        "dnf_reason": top_reason,
        "dnf_reason_books": reason_books,
    }


def arc_shape(sigs: list[EntrySig]) -> dict | None:
    """Do they start in dread and end in catharsis? From Finish-Flow arc columns."""
    with_arc = [s for s in sigs if s.arc_start and s.arc_end]
    if len(with_arc) < 5:
        return None
    pairs = Counter((s.arc_start, s.arc_end) for s in with_arc)
    (start, end), count = pairs.most_common(1)[0]
    if start == end:
        return None  # not a shape, just a mood
    return {"start": start, "end": end,
            "fraction": round(count / len(with_arc), 2), "n_arc": len(with_arc)}


def seasonality(sigs: list[EntrySig]) -> dict | None:
    """Emotion by month, year over year. Locked this pass: honestly needs 25 books
    AND a 12-month span before it can be anything but noise. Returns None until
    then (and even the computed form is out of scope for this pass)."""
    return None


# ── Archetype from the recency-weighted vector (B7.5) ──

_TYPES_BY_ID = {t["id"]: t for t in [*PERSONALITY_TYPES, DISCERNING_READER]}

# The population's mean emotion vector. Every archetype's score is measured as
# DEVIATION from what this baseline would already give it, because the raw sum is
# not comparable between archetypes: they hold emotions with wildly different base
# rates, and two of them hold an anti-emotion from the "it lost me" family that
# nobody ever tags, so their penalty term is free.
#
# Uncentered, the leader was not the archetype that fit the reader — it was the
# one holding the most commonly-tagged emotions. `control_intellectual`
# (recognition + dread + awe, and its only live anti is catharsis) took 43% of
# simulated readers against a 12.5% fair share, and a reader with an exactly even
# spread across all 14 experiential tags produced a FIVE-WAY tie that
# `PERSONALITY_TYPES` list order silently resolved in its favour.
#
# Recompute from real users once there are enough of them (see
# scripts/refresh_archetype_baseline.py). Until then this prior is a stand-in, and
# a wrong baseline is still strictly better than none: centering on the wrong
# numbers costs a few points of fairness, centering on nothing costs 10x.
#
# v3 vocabulary (21 feelings). No real reader has tagged the nine new feelings yet,
# so this is the mean of a simulated 12,000-reader population built from 19 kinds
# of book (Stage 3 of the Emotion & DNA rework). It is PROVISIONAL, and Stage 3
# measured how much that matters: with the baseline ~10% off, the smallest type
# fell to ~3% of readers and the largest rose to ~17%. Hence BASELINE_PROVISIONAL
# below. Replace it with real readers as soon as the gate allows:
#   python -m scripts.refresh_archetype_baseline --since <v3 launch date> --write
BASELINE_VECTOR: dict[str, float] = {
    "insight": 0.1, "awe": 0.076, "joy": 0.074, "amusement": 0.066,
    "attachment": 0.063, "grief": 0.062, "dread": 0.059, "shock": 0.05,
    "thrill": 0.047, "catharsis": 0.043, "recognition": 0.043, "rage": 0.043,
    "desire": 0.042, "beauty": 0.039, "hope": 0.039, "swoon": 0.032,
    "nostalgia": 0.029, "haunted": 0.029, "conflicted": 0.028, "longing": 0.024,
    "comfort": 0.015,
}

# True while BASELINE_VECTOR is an estimate rather than a measurement of real
# readers. While it is, every labelled reader is also shown their runner-up ("you
# sit between X and Y"): a guessed baseline can tilt the leader, and naming both is
# honest where naming one would overclaim. `refresh_archetype_baseline --write`
# sets this to False when it writes a baseline measured from real readers.
BASELINE_PROVISIONAL = True

# NO FREE_ANTI (DNA2). Every archetype anti_emotion must sit at or above this rate
# in BASELINE_VECTOR. Below it, the centered anti term 0.5*(pop_rate - reader_rate)
# is ~0 for everyone and the slot is dead weight. Every anti in the v3 table clears
# 0.03 on the current baseline; the lowest in use is swoon (0.032). Rarer feelings
# (comfort, longing, conflicted, nostalgia, haunted) are anchors only, never antis.
# Enforced by tests/test_dna_archetype_calibration.py::test_no_archetype_carries_a_free_anti.
ANTI_FLOOR_RATE = 0.03

# Below this gap the leader has not earned the noun outright, and the caller shows
# the runner-up alongside it. This is a HEDGE, not an abstention: a reader who is
# genuinely between two archetypes should be told which two, not handed a blank.
# Abstention is reserved for having no signal at all.
#
# SET AT A PERCENTILE, NOT A ROUND NUMBER. This is an absolute cut on `gap`, and
# centering moved `gap` onto a far smaller scale than the old fraction-of-leader
# margin lived on. The first value here (0.05) was carried over by eye from the old
# scale, where it sat above the median gap of 0.031 — so it hedged 69% of labelled
# readers. A hedge that fires on two readers in three is not a hedge; it is the
# default state, and it stops carrying information precisely when it matters.
#
# 0.012 is the ~22nd percentile of the gap distribution on correlated readers
# (p20 = 0.0105, p25 = 0.0133), measured with `python -m scripts.dna_bias_probe`.
# Stable at 20-25% across seeds and tag-count spread. Re-run that probe before
# changing this, and re-run it after ANY change to PERSONALITY_TYPES or
# BASELINE_VECTOR — both move the gap distribution underneath this number.
HEDGE_ARCHETYPE_GAP = 0.012

# Emotions that anchor at least one archetype. In v3 every feeling anchors one, so
# this only rules out a vector with no feelings at all (e.g. only retired tags,
# which canonicalize to nothing) — an abstention, not a score of zero.
_ANCHOR_SLUGS = frozenset(
    e for t in PERSONALITY_TYPES for e in t["primary_emotions"]
)


def _raw_archetype_score(freq: dict[str, float], t: dict) -> float:
    s = sum(freq.get(e, 0.0) for e in t["primary_emotions"])
    s -= 0.5 * sum(freq.get(e, 0.0) for e in t.get("anti_emotions", []))
    return s


# What each archetype scores on the average reader — the constant we subtract.
_BASELINE_OFFSET: dict[str, float] = {
    t["id"]: _raw_archetype_score(BASELINE_VECTOR, t) for t in PERSONALITY_TYPES
}


def score_archetype(
    current_freq: dict[str, float],
) -> tuple[str | None, dict[str, float], float]:
    """Score the 8 archetypes against the CURRENT (recency-weighted) vector, so the
    headline can actually change as the reader changes.

    Scores are centered on ``BASELINE_VECTOR``: a score of 0.0 means "exactly what
    the average reader would score here", positive means this reader leans that way
    more than most, negative less. They are therefore signed, and the old
    ``top <= 0`` abstention rule would have thrown away every reader who is simply
    less extreme than average.

    Returns (best_id | None, scores, gap). ``best_id`` is None in exactly one case:
    the reader's vector carries no anchor slug at all, meaning they have told us
    only what bored them. There is NO gap-based abstention — a close race still
    names a leader.

    ``gap`` is the absolute lead over second place, in the same units as the
    frequency vector, so it is comparable between readers. It is NOT a fraction of
    the leader's score — that quantity is meaningless once scores are centered and
    the leader can be negative — so it lives on the scale of the frequency vector
    itself, where a typical lead is ~0.03 rather than ~0.3.

    When ``gap`` falls below ``HEDGE_ARCHETYPE_GAP`` the label still stands but the
    caller shows the runner-up next to it. That is a hedge, not an abstention: a
    reader genuinely between two archetypes should be told which two, not handed a
    blank. The threshold is a percentile of the measured gap distribution, so it
    hedges roughly the closest fifth of readers rather than a majority of them.
    """
    scores: dict[str, float] = {
        t["id"]: round(_raw_archetype_score(current_freq, t) - _BASELINE_OFFSET[t["id"]], 4)
        for t in PERSONALITY_TYPES
    }

    if sum(current_freq.get(s, 0.0) for s in _ANCHOR_SLUGS) <= 0:
        return None, scores, 0.0

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    (best, top), (_, second) = ranked[0], ranked[1]
    return best, scores, round(top - second, 4)


# ── The Discerning Reader: assigned from verdicts, not feelings ──
#
# A reader for whom most books don't land has told us something true and specific
# about themselves, and scoring their feelings would bury it: the few books they do
# tag decide a feeling archetype that describes a reader they mostly aren't.
# Stage 3 tested this rule on hand-written discerning shelves (4 of 4 caught) and
# on a simulated population with ordinary verdict mixes (0% false positives).
DISCERNING_MIN_BOOKS = 8     # books carrying a verdict or a put-down
DISCERNING_SHARE = 0.6       # share that didn't land; Mixed counts half


def discerning_share(sigs: list[EntrySig]) -> tuple[float, int]:
    """(share of books that didn't land, number of books with a judgement).

    Books only. A book counts when it carries a verdict or was given up on
    (status ``abandoned``); ``paused`` is not a judgement and is left out.
    """
    judged = [s for s in sigs if s.source == "book" and (s.verdict or s.status == "abandoned")]
    if not judged:
        return 0.0, 0
    missed = sum(
        1.0 if (s.status == "abandoned" or s.verdict == "not_for_me")
        else 0.5 if s.verdict == "mixed" else 0.0
        for s in judged
    )
    return missed / len(judged), len(judged)


def is_discerning(sigs: list[EntrySig]) -> bool:
    share, n = discerning_share(sigs)
    return n >= DISCERNING_MIN_BOOKS and share >= DISCERNING_SHARE


def classify_reader(
    book_sigs: list[EntrySig], current_freq: dict[str, float],
) -> tuple[str | None, dict[str, float], float]:
    """The single archetype authority: the Discerning Reader gate, then the
    feeling scorer. Same return shape as ``score_archetype``; ``scores`` are
    always the feeling scores so callers can still show a feeling runner-up where
    that makes sense (it doesn't for the Discerning Reader — callers check)."""
    best, scores, gap = score_archetype(current_freq)
    if is_discerning(book_sigs):
        return DISCERNING_READER["id"], scores, 1.0
    return best, scores, gap


def show_runner_up(archetype_id: str | None, gap: float) -> bool:
    """Whether to name the runner-up beside the label ("between X and Y")."""
    if not archetype_id or archetype_id == DISCERNING_READER["id"]:
        return False
    return BASELINE_PROVISIONAL or gap < HEDGE_ARCHETYPE_GAP


def basis_for(archetype_id: str, sigs: list[EntrySig]) -> dict:
    """The evidence line under the label. Counts only — no adjectives.

    This is what turns the name from a bucket the reader was sorted into to a
    headline for a number they can go and check against their own shelf. Every
    figure here is countable by hand: "grief in 14 of your 31 books" is either
    true or it isn't, and the reader is the one who can tell.

    Books only — the caller passes book sigs, never journal days, because this
    line is rendered on public surfaces and says the word "books".
    """
    t = _TYPES_BY_ID[archetype_id]
    total = len(sigs)
    if archetype_id == DISCERNING_READER["id"]:
        share, judged = discerning_share(sigs)
        tally = {}
        for s in sigs:
            key = "gave_up" if s.status == "abandoned" else s.verdict
            if key:
                tally[key] = tally.get(key, 0) + 1
        return {
            "counts": [],
            "verdicts": [{"verdict": k, "books": v, "of": judged}
                         for k, v in sorted(tally.items(), key=lambda kv: -kv[1])],
            "top_rated_emotions": [],
            "top_rated_n": 0,
        }
    rows = []
    for slug in t["primary_emotions"]:
        n = sum(1 for s in sigs if slug in s.emotions)
        if n:
            rows.append({"emotion": slug, "books": n, "of": total})
    # What the reader reserves the top of their scale for. Three books is few
    # enough to be a real claim about specific books they'll remember.
    top_rated = sorted((s for s in sigs if s.intensity is not None), key=lambda s: -s.intensity)[:3]
    return {
        "counts": sorted(rows, key=lambda r: -r["books"]),
        "top_rated_emotions": sorted({e for s in top_rated for e in s.emotions}),
        "top_rated_n": len(top_rated),
    }


def archetype_dict(type_id: str) -> dict:
    t = _TYPES_BY_ID[type_id]
    return {"id": t["id"], "name": t["name"], "description": t["description"],
            "color": t["color"], "glyph": t["glyph"],
            "blind_spots": t["blind_spots"], "comfort_tropes": t["comfort_tropes"],
            # The shareable card's first-person lines (dna_card).
            "article": t["article"], "share_line": t["share_line"], "red_flag": t["red_flag"]}


def recent_counts(sigs: list["EntrySig"], n: int) -> dict[str, int]:
    """Books per feeling over the last `n` tagged books in reading order.

    What the season story's bloom and its "my last 6 books" numbers are drawn
    from. Books only: callers pass opened book sigs, never journal days.
    """
    counts: dict[str, int] = {}
    for s in [s for s in _reading_order(sigs) if s.emotions][-n:]:
        for slug in s.emotions:
            counts[slug] = counts.get(slug, 0) + 1
    return counts


# ── Aliveness: climate, seasons, firsts and the echo (DNA Aliveness spec) ──
#
# The archetype is the reader's climate: it changes rarely and means something
# when it does. Around it sits weather that is allowed to move every few books —
# the reading season, the firsts, and the echo after each save.
#
# Both switch rules (climate and season) depend on the ORDER books arrived, so
# instead of storing "the current archetype" and nudging it on each save, the
# shelf is replayed in reading order and the rules applied from the start. An
# edit, a delete or a backdated import then gives the same answer every time,
# and nothing has to be migrated when a rule changes.
#
# Numbers from scripts/dna_alive_probe.py (simulated readers, real engine):
#   - today's rule (120-day fade, no margin) changes the label 20–28 times per 100
#     books on mixed shelves; this one about 5, while ~87% of readers whose taste
#     really changes still reach their new archetype, a median ~15 books later.
#   - a 6-book season with a 2-save confirmation turns about every 6 books.
#   - firsts at these thresholds fire on ~12% of saves.

CLIMATE_HALF_LIFE_DAYS = 240     # the archetype's vector; `current` stays on 120
ARCHETYPE_SWITCH_MARGIN = 0.03   # a new archetype must lead the current one by this…
ARCHETYPE_SWITCH_CONFIRM = 2     # …on this many saves in a row
DISCERNING_EXIT_SHARE = 0.55     # enter at DISCERNING_SHARE, leave below this
SEASON_WINDOW = 6                # the season is the last N tagged books
SEASON_CONFIRM = 2               # a new season must win this many saves in a row
SEASON_MIN_BOOKS = 10            # below this the window is most of the shelf
SEASON_MIN_SPAN_DAYS = 21        # …and the window must span this many days of read dates
# The echo says a book "pulled you toward" its archetype only when saving it
# raised that archetype's score by at least the switch margin — the same lead
# the archetype itself needs to change (fix brief #5). Below it the echo says
# "reads like". Measured on simulated shelves (12–40 books): with VERDICT_VOTE a
# "mixed" 3–4/10 book raises its type by a median 0.020 (p90 0.037), a "liked"
# one 0.040, a "liked" 8–10 0.093; "not for me" raises nothing.
PULL_MIN_RISE = ARCHETYPE_SWITCH_MARGIN
TIPPING_GAP = 0.01               # "leaning toward" when a rival is within this
TIPPING_GAP_PROVISIONAL = 0.02   # …looser while the baseline is a guess
FIRST_BLIND_SPOT_BOOKS = 15      # a feeling never tagged in the first N+ books
FIRST_RETURN_GAP = 20            # a feeling back after N+ books away…
FIRST_RETURN_MIN_SEEN = 2        # …that had been tagged at least this often

# Part of the snapshot's rule stamp: changing any of these changes labels for
# reasons that are ours, not the reader's, so dna_service suppresses the "your
# DNA shifted" notification across such a change (the same way it does for an
# edit to the archetype table).
CLIMATE_RULES = (f"hl{CLIMATE_HALF_LIFE_DAYS}:m{ARCHETYPE_SWITCH_MARGIN}"
                 f":c{ARCHETYPE_SWITCH_CONFIRM}:dx{DISCERNING_EXIT_SHARE}"
                 f":v{VERDICT_VOTE['mixed']}/{VERDICT_VOTE['not_for_me']}"
                 f":s{SEASON_MIN_SPAN_DAYS}")

_TYPE_ORDER = [t["id"] for t in PERSONALITY_TYPES]
_DISCERNING_ID = DISCERNING_READER["id"]


def _order_key(s: EntrySig) -> tuple:
    """Read date, then when it was logged, then id.

    Ties on the read date used to break on entry id alone — a random UUID. Every
    book logged without a finish date of its own shares its logging day, so a
    reader who shelved a dozen books in an evening had them replayed in random
    order, and each new save landed at a random place among them and reshuffled
    the season's six-book window: the season "turned" on books that hadn't
    changed (fix brief #4). Logged order keeps a new save at the end of its day.
    """
    return (s.ts, s.logged or s.ts, s.entry_id or "")


def _reading_order(sigs: list[EntrySig]) -> list[EntrySig]:
    """Opened books in the order they were read (_order_key) — deterministic,
    and stable under a new save."""
    return sorted(opened_only(sigs), key=_order_key)


def _normalized(raw: dict[str, float]) -> dict[str, float]:
    total = sum(raw.values())
    if total <= 0:
        return {s: 0.0 for s in _ALL_SLUGS}
    return {s: raw.get(s, 0.0) / total for s in _ALL_SLUGS}


def _rival(archetype_id: str, scores: dict[str, float]) -> str | None:
    others = [t for t in _TYPE_ORDER if t != archetype_id and t in scores]
    return max(others, key=lambda t: scores[t]) if others else None


def leaning(archetype_id: str | None, scores: dict[str, float]) -> str | None:
    """The archetype the reader is leaning toward, or None.

    Shown when the nearest rival has caught up with the reader's own archetype or
    passed it — which, under the switch margin, it can do for a while without
    taking the label. Never for the Discerning Reader, which isn't scored on
    feelings, so a feeling rival means nothing against it.
    """
    if not archetype_id or archetype_id == _DISCERNING_ID or archetype_id not in scores:
        return None
    gap = TIPPING_GAP_PROVISIONAL if BASELINE_PROVISIONAL else TIPPING_GAP
    rival = _rival(archetype_id, scores)
    if rival is None:
        return None
    return rival if scores[rival] >= scores[archetype_id] - gap else None


def replay_climate(book_sigs: list[EntrySig],
                   journal_sigs: list[EntrySig] | None = None) -> dict:
    """The archetype, replayed book by book under the switch margin.

    One step per tagged book, from the MIN_BOOKS_FOR_DNA-th on. At each step the
    archetype vector is what `frequency_vector(weighted, intensity_weighted,
    votes, half_life=CLIMATE_HALF_LIFE_DAYS)` would give at that book's date over every
    book and journal day up to it. Computed incrementally: the recency factor
    `exp(-ln2·(now-ts)/hl)` splits into a per-entry term and a per-step term, and
    the per-step term (like the mean intensity) is common to every entry, so it
    cancels when the vector is normalized.

    Journal days between books count toward the next step; journal days after
    the latest book wait for the next book. The climate moves on books.

    Returns {archetype_id, scores, margin, eras}. `eras` oldest first:
    {id, from, to, books}, where `to` is None for the current one.
    """
    books_all = _reading_order(book_sigs)
    tagged = [b for b in books_all if b.emotions]
    out = {"archetype_id": None, "scores": {}, "margin": 0.0, "eras": []}
    if len(tagged) < MIN_BOOKS_FOR_DNA:
        return out
    journal = sorted((j for j in (journal_sigs or []) if j.emotions), key=lambda j: j.ts)
    # Anchored on the NEWEST entry so every exponent is <= 0: a far-past date
    # underflows to a weight of 0 (as recency_weight always did) instead of a
    # far-future typo overflowing and taking the whole DNA down with it.
    t_ref = max([tagged[-1].ts] + [j.ts for j in journal[-1:]])

    def term(s: EntrySig) -> float:
        days = (s.ts - t_ref).total_seconds() / 86400.0
        return (math.exp(_LN2 * days / CLIMATE_HALF_LIFE_DAYS) * s.intensity
                * vote_weight(s) / len(s.emotions))

    raw: dict[str, float] = {}
    ji = bi = 0
    judged = missed = 0.0
    displayed: str | None = None
    cand: str | None = None
    streak = 0
    eras: list[dict] = []
    scores: dict[str, float] = {}
    for k, book in enumerate(tagged, start=1):
        t = book.ts
        while ji < len(journal) and journal[ji].ts <= t:
            for e in journal[ji].emotions:
                raw[e] = raw.get(e, 0.0) + term(journal[ji])
            ji += 1
        for e in book.emotions:
            raw[e] = raw.get(e, 0.0) + term(book)
        # Judgements (verdicts and put-downs) on every opened book up to here,
        # tagged or not — the Discerning Reader is assigned from those.
        while bi < len(books_all) and _order_key(books_all[bi]) <= _order_key(book):
            s = books_all[bi]
            if s.source == "book" and (s.verdict or s.status == "abandoned"):
                judged += 1
                missed += (1.0 if (s.status == "abandoned" or s.verdict == "not_for_me")
                           else 0.5 if s.verdict == "mixed" else 0.0)
            bi += 1
        if k < MIN_BOOKS_FOR_DNA:
            continue
        best, scores, _ = score_archetype(_normalized(raw))
        share = missed / judged if judged else 0.0
        before = displayed
        if displayed == _DISCERNING_ID:
            if judged < DISCERNING_MIN_BOOKS or share < DISCERNING_EXIT_SHARE:
                displayed = best
        elif judged >= DISCERNING_MIN_BOOKS and share >= DISCERNING_SHARE:
            displayed = _DISCERNING_ID
        elif displayed is None:
            displayed = best
        elif best is not None and best != displayed and \
                scores[best] - scores.get(displayed, float("-inf")) >= ARCHETYPE_SWITCH_MARGIN:
            streak = streak + 1 if cand == best else 1
            cand = best
            if streak >= ARCHETYPE_SWITCH_CONFIRM:
                displayed = best
        else:
            cand, streak = None, 0
        if displayed != before:
            cand, streak = None, 0
            if eras:
                eras[-1]["to"] = t
            eras.append({"id": displayed, "from": t, "to": None, "books": 0})
        if eras:
            eras[-1]["books"] += 1

    # Put-downs and verdicts on untagged books after the last tagged one still
    # count toward the Discerning Reader — they're often exactly the books a
    # reader doesn't bother tagging. Fold them in and re-check that rule alone.
    tail_ts = None
    while bi < len(books_all):
        s = books_all[bi]
        if s.source == "book" and (s.verdict or s.status == "abandoned"):
            judged += 1
            missed += (1.0 if (s.status == "abandoned" or s.verdict == "not_for_me")
                       else 0.5 if s.verdict == "mixed" else 0.0)
            tail_ts = s.ts
        bi += 1
    if tail_ts is not None:
        share = missed / judged if judged else 0.0
        before = displayed
        if displayed == _DISCERNING_ID and (judged < DISCERNING_MIN_BOOKS or share < DISCERNING_EXIT_SHARE):
            displayed = score_archetype(_normalized(raw))[0]
        elif displayed != _DISCERNING_ID and judged >= DISCERNING_MIN_BOOKS and share >= DISCERNING_SHARE:
            displayed = _DISCERNING_ID
        if displayed != before:
            if eras:
                eras[-1]["to"] = tail_ts
            eras.append({"id": displayed, "from": tail_ts, "to": None, "books": 0})

    if displayed == _DISCERNING_ID:
        margin = 1.0
    elif displayed in scores:
        rival = _rival(displayed, scores)
        margin = round(scores[displayed] - scores[rival], 4) if rival else 0.0
    else:
        margin = 0.0
    return {"archetype_id": displayed, "scores": scores, "margin": margin, "eras": eras}


def _season_can_turn(window: list[EntrySig]) -> bool:
    """A window can start or turn a season only when its newest book has a read
    date of its own and its dated books span SEASON_MIN_SPAN_DAYS (#29). An
    undated book's `ts` is the day it was logged, which says nothing about when
    it was read."""
    dated = [s for s in window if s.dated]
    return (window[-1].dated and len(dated) >= 2
            and (dated[-1].ts - dated[0].ts).days >= SEASON_MIN_SPAN_DAYS)


def replay_season(book_sigs: list[EntrySig]) -> dict:
    """The reading season: the archetype the last SEASON_WINDOW tagged books point
    to, under a SEASON_CONFIRM-save confirmation. Books only — a season is about
    what the reader has been reading. No time decay inside the window; feelings
    vote by verdict (VERDICT_VOTE), and only a window that spans real time can
    move it (_season_can_turn).

    Returns {season_id, seasons}; `seasons` oldest first, {id, from, to, books}.
    """
    tagged = [b for b in _reading_order(book_sigs) if b.emotions]
    out = {"season_id": None, "seasons": []}
    if len(tagged) < SEASON_MIN_BOOKS:
        return out
    current: str | None = None
    cand: str | None = None
    cand_day = None
    streak = 0
    seasons: list[dict] = []
    for k in range(SEASON_MIN_BOOKS, len(tagged) + 1):
        window = tagged[k - SEASON_WINDOW:k]
        t = tagged[k - 1].ts
        if not _season_can_turn(window):
            # Six books logged in an evening are not a season (#29): this save
            # neither starts nor confirms one, and doesn't break a streak either.
            if seasons:
                seasons[-1]["books"] += 1
            continue
        best = book_archetype_of(window, votes=True)
        before = current
        if current is None:
            current = best
        elif best is not None and best != current:
            if cand != best:
                cand, streak, cand_day = best, 0, t.date()
            streak += 1
            # …confirmed on a later read day than it began: a turn can't be
            # made of books logged together (#29).
            if streak >= SEASON_CONFIRM and t.date() != cand_day:
                current = best
        else:
            cand, streak = None, 0
        if current != before:
            cand, streak = None, 0
            if seasons:
                seasons[-1]["to"] = t
            seasons.append({"id": current, "from": t, "to": None, "books": 0})
        if seasons:
            seasons[-1]["books"] += 1
    return {"season_id": current, "seasons": seasons}


def book_archetype_of(sigs: list[EntrySig], prefer: tuple[str | None, ...] = (),
                      votes: bool = False) -> str | None:
    """The archetype a handful of books point to on their own — one book for the
    echo, the season window for the season. Intensity-scaled like the climate,
    no time decay. A tie (say a book tagged only "thrill", a primary of two
    archetypes) goes to the first of `prefer` that is tied, then table order."""
    tagged = [s for s in sigs if s.emotions]
    if not tagged:
        return None
    best, scores, _ = score_archetype(
        frequency_vector(tagged, weighted=False, intensity_weighted=True, votes=votes))
    if best is None:
        return None
    top = scores[best]
    tied = [t for t in _TYPE_ORDER if scores[t] >= top - 1e-6]
    for p in prefer:
        if p in tied:
            return p
    return tied[0]


def firsts(book_sigs: list[EntrySig]) -> list[dict]:
    """Dated moments from the reader's own shelf, oldest first. Books only.

    - first:    a feeling tagged for the first time after FIRST_BLIND_SPOT_BOOKS+
                tagged books without it — a blind spot broken.
    - return:   a feeling tagged FIRST_RETURN_MIN_SEEN+ times before, back after
                FIRST_RETURN_GAP+ tagged books away. `gap` = books away.
    - spectrum: the book that completed all of the feelings.

    Thresholds are set so moments fire on roughly one save in eight; looser ones
    fired on a third of saves and stopped meaning anything.
    """
    tagged = [b for b in _reading_order(book_sigs) if b.emotions]
    seen: Counter = Counter()
    last: dict[str, int] = {}
    out: list[dict] = []
    spectrum_done = False

    def moment(kind: str, s: EntrySig, emotion: str | None, gap: int | None = None) -> dict:
        return {"kind": kind, "emotion": emotion, "gap": gap, "entry_id": s.entry_id,
                # No read date, no date: the day it was logged is not when it
                # was read, and printing it is how "Moments" dated months-old
                # books by the day they were shelved (fix brief #8).
                "title": s.title, "date": s.ts.date().isoformat() if s.dated else None}

    for i, s in enumerate(tagged):
        for e in s.emotions:
            if seen[e] == 0 and i >= FIRST_BLIND_SPOT_BOOKS:
                out.append(moment("first", s, e))
            elif seen[e] >= FIRST_RETURN_MIN_SEEN and i - last[e] - 1 >= FIRST_RETURN_GAP:
                out.append(moment("return", s, e, i - last[e] - 1))
        for e in s.emotions:
            seen[e] += 1
            last[e] = i
        if not spectrum_done and len(seen) == len(_ALL_SLUGS):
            spectrum_done = True
            out.append(moment("spectrum", s, None))
    return out


def settle_moments(replayed: list[dict], recorded: list[dict], book_sigs: list[EntrySig]) -> list[dict]:
    """Moments as they happened, from what was recorded plus what is new (#33).

    The replay (`firsts`) re-decides every moment from the whole shelf, so an edit
    that tags a feeling on an earlier book, or moves a book's date, takes a first
    away from the book it happened on. Instead:

    - a recorded moment stays on its book while that book still carries the
      feeling (and exists); otherwise it is gone;
    - a replayed moment is added only if it doesn't repeat one recorded: one
      first per feeling, one spectrum, one return per feeling per book. So an
      edit can add a moment (a feeling tagged for the first time) but never
      take one from the book it happened on.

    Titles and dates are read from the book as it is now, so a corrected finish
    date still dates its moment (the #8 rule). Oldest first, like `firsts`.
    """
    by_id = {s.entry_id: s for s in opened_only(book_sigs) if s.emotions}

    def holds(m: dict) -> bool:
        # A moment on an earlier read of a reread book is judged on that read
        # (dna_service._moments_record), not on the read the DNA now counts.
        if m.get("held_by_read") is not None:
            return m["held_by_read"]
        s = by_id.get(m["entry_id"])
        return s is not None and (m["emotion"] is None or m["emotion"] in s.emotions)

    kept = [m for m in recorded if holds(m)]
    taken = {("first", m["emotion"]) if m["kind"] == "first" else
             ("spectrum",) if m["kind"] == "spectrum" else
             ("return", m["emotion"], m["entry_id"]) for m in kept}
    for m in replayed:
        key = (("first", m["emotion"]) if m["kind"] == "first" else
               ("spectrum",) if m["kind"] == "spectrum" else
               ("return", m["emotion"], m["entry_id"]))
        if key not in taken and holds(m):
            kept.append(m)
            taken.add(key)

    # A moment kept on an earlier read may be on a book whose counted read has no
    # feeling at all, so it isn't in by_id; its title is the book's, its date the
    # read's own finish (never the counted read's).
    any_by_id = {s.entry_id: s for s in book_sigs}
    out = []
    for m in kept:
        s = any_by_id.get(m["entry_id"])
        if s is None:
            continue
        date = (m.get("read_date") if m.get("held_by_read") is not None
                else s.ts.date().isoformat() if s.dated else None)
        out.append({"kind": m["kind"], "emotion": m["emotion"], "gap": m.get("gap"),
                    "entry_id": m["entry_id"], "title": s.title, "date": date})
    return sorted(out, key=lambda m: _order_key(any_by_id[m["entry_id"]]))


def dna_state(book_sigs: list[EntrySig], journal_sigs: list[EntrySig] | None = None) -> dict:
    """Climate, season, leaning and moments for a shelf, all from one replay."""
    climate = replay_climate(book_sigs, journal_sigs)
    season = replay_season(book_sigs)
    return {
        **climate,
        **season,
        "leaning_id": leaning(climate["archetype_id"], climate["scores"]),
        "moments": firsts(book_sigs),
    }


def _moment_key(m: dict) -> list:
    return [m["kind"], m["emotion"], m["entry_id"]]


def compact_state(state: dict) -> dict:
    """The few facts the NEXT echo compares against: what the reader was told
    last time. Stored in the cached payload; JSON-safe."""
    return {
        "archetype_id": state["archetype_id"],
        "season_id": state["season_id"],
        "leaning_id": state["leaning_id"],
        "moment_keys": [_moment_key(m) for m in state["moments"]],
    }


def echo_for(entry_id: str | None, book_sigs: list[EntrySig],
             journal_sigs: list[EntrySig] | None = None,
             after: dict | None = None, prev: dict | None = None) -> dict | None:
    """What saving this book did, as one line and at most one extra.

    The first line is a pure difference — the shelf with the book against the
    same shelf without it — so it is the same whichever process computes it, and
    a backdated book is judged where it sits in reading order.

    The extra is measured against `prev`, the state the reader was last shown
    (`compact_state` of the previous payload). Against "the shelf without this
    book" an edit would re-announce its own old firsts, and the shift or season
    it caused weeks ago, every time it was saved. With no `prev` (a first
    computation, or a cache from before this layer) there is no extra: nothing
    is announced that we can't show is new.

    {entry_id, book_type, relation, extra}:
      relation  deepened  — the book points to the reader's own archetype
                pulled    — it points elsewhere, and saving it raised that score
                            by PULL_MIN_RISE or more
                reads_like — anything else (below the DNA gate, or the score
                             rose by less; the echo never claims a pull it can't show)
      extra     the first that applies of shift, season, first/return/spectrum,
                leaning — or None.
    """
    if not entry_id:
        return None
    opened = opened_only(book_sigs)
    target = next((s for s in opened if s.entry_id == entry_id), None)
    if target is None or not target.emotions:
        return None
    after = after or dna_state(book_sigs, journal_sigs)
    before = dna_state([s for s in book_sigs if s.entry_id != entry_id], journal_sigs)
    climate = after["archetype_id"]
    book_type = book_archetype_of([target], prefer=(after["season_id"], climate))
    if climate is None:
        relation = "reads_like"
    elif book_type == climate:
        relation = "deepened"
    elif before["scores"] and (after["scores"].get(book_type, 0.0)
                               - before["scores"].get(book_type, 0.0)) >= PULL_MIN_RISE:
        relation = "pulled"
    elif not before["scores"]:
        relation = "pulled"
    else:
        relation = "reads_like"

    extra = None
    if prev is not None:
        had = {tuple(k) for k in prev.get("moment_keys") or []}
        new = [m for m in after["moments"]
               if m["entry_id"] == entry_id and tuple(_moment_key(m)) not in had]
        # A shift or a season turn is announced on this save only when THIS book
        # points to the new archetype. Both switch on a streak, so the save that
        # confirms one can be a book of a different type entirely — and the toast
        # then read "Deep in Soft Masochist territory. Your season just turned:
        # Adrenaline Seeker", crediting the turn to a book that pulled the other
        # way (fix brief #4). The turn itself is still shown on the DNA page.
        if (prev.get("archetype_id") and climate and prev["archetype_id"] != climate
                and book_type == climate):
            extra = {"kind": "shift", "from": prev["archetype_id"], "to": climate}
        # A first season isn't a turn: there has to have been one before.
        elif (prev.get("season_id") and after["season_id"] and after["season_id"] != prev["season_id"]
              and book_type == after["season_id"]):
            extra = {"kind": "season", "id": after["season_id"], "home": after["season_id"] == climate}
        elif new:
            extra = {"kind": new[0]["kind"], "emotion": new[0]["emotion"], "gap": new[0]["gap"]}
        elif after["leaning_id"] and after["leaning_id"] != prev.get("leaning_id"):
            extra = {"kind": "leaning", "id": after["leaning_id"]}
    return {"entry_id": entry_id, "book_type": book_type, "relation": relation, "extra": extra}

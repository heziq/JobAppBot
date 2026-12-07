"""Free pre-screen: read the posting and reject only what the text states outright.

This is the first half of `screen.py` with the model taken out. Screening
already fetches the description server-side and already checks it for a stated
sponsorship refusal before paying for a model call; the only thing the paid
step adds for a posting that says "U.S. citizenship is required" is the price.

So this module runs that reading on its own:

  1. `descriptions.fetch_description` (Workday / Greenhouse / Lever /
     SmartRecruiters / Ashby / hiring.cafe / startup.jobs / YC -- no browser,
     no model),
  2. the citizenship / clearance / export-control phrases below,
  3. `descriptions.stated_refusal` for a stated sponsorship refusal,
  4. `descriptions.infer_min_yoe` against `rules.max_min_yoe`, for the two
     sources with no experience field at all (Greenhouse, Ashby). The rule
     already rejects this at scan time for a source that states years of
     experience as metadata; it cannot reject what it never sees. Without this
     check a posting that states "5+ years" in its body only ever shows up as
     a zeroed-out level score, not a suitability conclusion: `scoring.py` reads
     the body for the score, but `suitability.assess` reads the stored job
     row, and nothing wrote the number back into it.

A hit is stored in `screenings` exactly as the existing phrase-rule path does
(`model: "phrase-rule"`, `cost_usd: 0`), so suitability turns it into **Not
suitable** with the matched sentence as evidence, and the UI needs no new
concept.

**A miss stores nothing.** The posting may still be unsuitable for a reason only
a web search can establish -- an employer with no H-1B filing history reads as
"unlikely" only after one -- and a stored row would mark the job screened and
hide it from `store.unscreened()` forever. Silence here means "not decided",
not "fine".
"""
from __future__ import annotations

import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from jobFilter.descriptions import fetch_description, stated_refusal, infer_min_yoe
from jobFilter.descriptions import _YOE as _YOE_PATTERN
from jobFilter.store import Store

# Boilerplate that mentions citizenship without restricting it: EEO statements
# ("regardless of citizenship"), benefit blurbs, and the common listing of
# acceptable statuses that *includes* sponsorship. Checked per sentence, before
# the restriction patterns, so one careless phrase cannot reject a whole role.
_VETO = re.compile(
    r"equal (employment )?opportunity|eeo\b|affirmative action|without regard to|regardless of|"
    r"discriminat|protected veteran|protected class|race, color|gender identity|"
    r"we sponsor|will sponsor|sponsorship is available|visa sponsorship available|polygraph protection act",
    re.I)

# Each entry: (tag, pattern). Written against the wordings these postings
# actually use; anything vaguer belongs to screening, not here. Gaps are
# `[^\n]` rather than `[^.\n]`: matching happens per sentence already, and
# "U.S." puts periods in the middle of the very phrases being matched.
_US = r"(?:u\.?\s?s\.?|united states)"
_RESTRICTIONS: tuple[tuple[str, re.Pattern], ...] = (
    # "U.S. citizen or permanent resident" is a rejection for an F-1 candidate
    # even though it sounds inclusive: neither status is reachable from OPT.
    # Checked before the plain citizenship patterns, which it also matches, so
    # the stored evidence carries the more precise tag.
    ("citizenship or green card only", re.compile(
        rf"must\s+be\s+(?:a\s+)?{_US}\s+citizen\s+or\s+(?:a\s+)?(?:lawful\s+)?permanent\s+resident|"
        rf"{_US}\s+citizens?\s+(?:or|and)\s+(?:lawful\s+)?permanent\s+residents?\s+only|"
        r"citizens?\s+or\s+green\s+card\s+holders?\s+only", re.I)),
    ("citizenship", re.compile(
        rf"(?:{_US}|american)\s+citizenship\s+(?:is\s+)?(?:required|mandatory)|"
        rf"requires?\s+{_US}\s+citizenship|"
        rf"must\s+be\s+(?:an?\s+)?{_US}\s+citizen|"
        rf"{_US}\s+citizens?\s+only|"
        rf"(?:open|limited|restricted|available)\s+(?:only\s+)?to\s+{_US}\s+citizens|"
        rf"only\s+{_US}\s+citizens\s+(?:are\s+)?(?:eligible|considered)|"
        # Added 2026-12-04 from postings that reached the list: "only U.S. citizens
        # will be hired", "Must US Citizen", "you must also be a U.S. Citizen",
        # "Be a US Citizen with no dual citizenship", "proof of U.S. citizenship,
        # which is required", "United States Citizenship and ... clearance are required".
        rf"only\s+{_US}\s+citizens\s+(?:will|may|can|shall)\b|"
        # "or" opens the bar to someone else -- unless it is "or U.S. national".
        rf"must\s+(?:also\s+)?(?:be\s+)?(?:an?\s+)?{_US}\s+citizen\b(?!\s*(?:,|or\b(?!\s+(?:an?\s+)?{_US}\s+national)))|"
        rf"^\W*be\s+an?\s+{_US}\s+citizen\b(?!\s*(?:,|or\b(?!\s+(?:an?\s+)?{_US}\s+national)))|"
        rf"proof\s+of\s+{_US}\s+citizenship|"
        rf"{_US}\s+citizenship\b[^\n]{{0,80}}\b(?:is|are)\s+required", re.I)),
    ("security clearance", re.compile(
        r"(?:active|current|existing|interim)\s+(?:u\.?\s?s\.?\s+)?(?:government[- ]issued\s+)?"
        r"(?:secret|top secret|ts/sci|dod|security)\s*clearance|"
        r"(?:ability|able)\s+to\s+obtain(?:\s+and\s+maintain)?[^\n]{0,60}clearance|"
        r"(?:security|secret|ts/sci|public trust)\s+clearance\s+(?:is\s+)?(?:required|mandatory)|"
        r"requires?[^\n]{0,40}security\s+clearance|"
        r"must\s+(?:possess|hold|have|be able to obtain)[^\n]{0,40}clearance|"
        # "Active TS/SCI with Polygraph", "TS Clearance with Customer Appropriate
        # Polygraph", "active TS/SCI security clearance": no civilian role names these.
        r"\bts\s?/\s?sci\b|\bpolygraph\b|top\s+secret\s+(?:clearance|/|with|sci|eligib)|"
        r"(?:active|current)[^\n]{0,40}government\s+security\s+clearance", re.I)),
    ("ITAR / export control", re.compile(
        rf"\bitar\b|"
        rf"export[- ]control(?:led|s)?[^\n]{{0,80}}(?:{_US}\s+person|citizen|permanent resident)|"
        rf"{_US}\s+person[^\n]{{0,80}}(?:itar|export[- ]control)|"
        rf"requires?[^\n]{{0,30}}{_US}\s+person|"
        rf"must\s+be\s+(?:a\s+)?{_US}\s+person\b|"
        # NASA's designated-country rule (JPL and NASA contractors): China is on
        # the list, so it is a bar for a Chinese national on F-1 whatever else
        # the posting says.
        r"designated\s+countr", re.I)),
)

# "U.S." ends in a period, so a naive sentence split cuts "must be a U.S.
# citizen" in half and every citizenship pattern misses. Fragments ending in a
# known abbreviation are glued back onto the next one.
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?;:])\s+|\n+")
_ABBREVIATION = re.compile(r"(?:\b(?:u\.\s?s|u\.\s?s\.\s?a|e\.g|i\.e|inc|ltd|llc|co|corp|no|mr|mrs|ms|dr|vs|etc|ph\.d|a\.m|p\.m)\.|"
                           r"\b[A-Za-z]\.)$", re.I)


def sentences(text: str) -> list[str]:
    merged: list[str] = []
    for part in _SENTENCE_SPLIT.split(text or ""):
        if merged and _ABBREVIATION.search(merged[-1]):
            merged[-1] = merged[-1] + " " + part
        else:
            merged.append(part)
    return merged


def restriction(text: str) -> Optional[tuple[str, str]]:
    """(tag, the sentence that states it) for a citizenship/clearance bar, or None.

    The sentence is returned rather than a boolean because this rejects a job
    without a model having read it: an unexplained rejection is worse than the
    screening it saves, so the evidence has to be inspectable in the UI.
    """
    if not text:
        return None
    for sentence in sentences(text):
        if not sentence.strip() or _VETO.search(sentence):
            continue
        for tag, pattern in _RESTRICTIONS:
            if pattern.search(sentence):
                return tag, " ".join(sentence.split())[:300]
    return None


def _experience_evidence(text: str) -> str:
    """The sentence stating the posting's minimum years of experience, for the stored evidence."""
    for sentence in sentences(text):
        if _YOE_PATTERN.search(sentence):
            return " ".join(sentence.split())[:300]
    return ""


def prescreen_job(store: Store, row: dict[str, Any], rules: Optional[dict] = None,
                  description: Optional[str] = None) -> dict[str, Any]:
    """Read one posting and store a verdict only when the text states a blocker.

    Returns {"outcome": blocked|clear|no_description, ...} for the caller's counts.
    `rules` is the config's `rules` block; its `max_min_yoe` is the only field
    read here. `description` is a body already stored, read instead of fetching
    (see `recheck_stored`). Omitted (as in the existing tests), the experience check is
    simply skipped -- same as before this existed.
    """
    t0 = time.time()
    job = row["job"]
    if description is None:
        description = fetch_description(row)
        if description.strip():
            # Whatever this request cost, the local score and any later screening get it free.
            store.save_description(row["id"], description)
    if not description.strip():
        return {"outcome": "no_description", "id": row["id"]}

    found = restriction(description)
    refusal = None if found else stated_refusal(description)
    # Same two-tier ceiling the scan-time rule uses: a title that says new grad
    # buys a stated minimum some room, a title that does not says nothing.
    from jobFilter.filters import experience_limit
    limit = experience_limit(job.get("title") or "", rules or {})
    over_experience = None
    if not found and not refusal and limit is not None:
        yoe, _ng = infer_min_yoe(description)
        if yoe is not None and yoe > limit:
            over_experience = yoe
    if not found and not refusal and over_experience is None:
        return {"outcome": "clear", "id": row["id"], "description_chars": len(description)}

    base = {
        "status": "ok", "intern_return_requirement": "not_mentioned", "fit_score": 2,
        "sources": [job.get("apply_url")] if job.get("apply_url") else [],
        "model": "phrase-rule", "cost_usd": 0.0, "seconds": round(time.time() - t0, 1),
        "description_chars": len(description),
    }
    if found:
        tag, sentence = found
        data = {**base, "verdict": "unlikely", "new_grad_fit": None,
                "statement": "not_mentioned", "requires_citizenship": True,
                "summary": f"The posting states a {tag} requirement, which an F-1 candidate cannot meet. "
                           "Decided from the posting text alone; no model was called.",
                "evidence": [sentence]}
        tag_label = tag
    elif refusal:
        data = {**base, "verdict": "unlikely", "new_grad_fit": None,
                "statement": "no_sponsorship", "requires_citizenship": None,
                "summary": "The posting states it does not offer visa sponsorship. "
                           "Decided from the posting text alone; no model was called.",
                "evidence": [refusal]}
        tag_label = "no sponsorship"
    else:
        # A stated experience minimum says nothing about sponsorship, so the
        # verdict stays unknown -- only new_grad_fit is settled. Rejecting it
        # here, rather than only scoring it low, also keeps it out of
        # store.unscreened(): without a stored verdict it would still be sent
        # to the paid AI screening, to pay for finding the same sentence again.
        sentence = _experience_evidence(description) or \
            f"The posting's text implies at least {over_experience} years of experience."
        data = {**base, "verdict": None, "new_grad_fit": False,
                "statement": "not_mentioned", "requires_citizenship": None,
                "summary": f"The posting states at least {over_experience} years of experience, above your "
                           f"configured limit of {limit}. Decided from the posting text alone; no model was called.",
                "evidence": [sentence]}
        tag_label = f"{over_experience}+ years required"
    store.save_screening(row["id"], data)
    return {"outcome": "blocked", "id": row["id"], "tag": tag_label,
            "evidence": data["evidence"][0], "summary": data["summary"]}


def prescreen_batch(store: Store, rows: list[dict[str, Any]], concurrency: int = 8,
                    progress: Callable[[dict[str, Any]], None] = lambda s: None,
                    stop: Optional[threading.Event] = None,
                    rules: Optional[dict] = None) -> dict[str, Any]:
    """Pre-screen rows in parallel. Network-bound and free, so wider than screening.

    Each worker thread opens one Store of its own (sqlite connections are not
    shared across threads) and keeps it for every row it handles. Opening one per
    row, with the migrations each open ran, is what made workers lock each other out.
    """
    counts = {"blocked": 0, "clear": 0, "no_description": 0, "failed": 0}
    blocked: list[dict[str, Any]] = []
    lock = threading.Lock()
    per_thread = threading.local()
    opened: list[Store] = []

    def connection() -> Store:
        local = getattr(per_thread, "store", None)
        if local is None:
            local = per_thread.store = Store(store.path, migrate=False)
            with lock:
                opened.append(local)
        return local

    def one(row: dict[str, Any]) -> None:
        if stop is not None and stop.is_set():
            return
        try:
            result = prescreen_job(connection(), row, rules=rules)
        except Exception as e:  # a dead link, an ATS that changed shape or a busy database is not fatal
            result = {"outcome": "failed", "id": row["id"], "error": str(e)[:200]}
        with lock:
            counts[result["outcome"]] += 1
            if result["outcome"] == "blocked":
                blocked.append({**result, "title": row["job"].get("title"), "company": row["job"].get("company")})
            progress({"counts": dict(counts), "done": sum(counts.values()), "total": len(rows),
                      "last": f"{row['job'].get('company', '')}: {row['job'].get('title', '')}"})

    try:
        with ThreadPoolExecutor(max_workers=max(1, int(concurrency))) as pool:
            list(pool.map(one, rows))
    finally:
        for local in opened:
            local.close()
    return {"counts": counts, "blocked": blocked, "total": len(rows)}


def recheck_stored(store: Store, rules: Optional[dict] = None, limit: int = 5000) -> dict[str, Any]:
    """Re-read the postings already stored, with the current rules. No network.

    The automatic pre-screen reads each posting once (`unread_only`), and a clear
    result stores nothing, so a posting read before a phrase was added would
    never be checked against it. This runs every unscreened job whose body is
    already stored through the same rules, at the cost of a decompress each --
    1,237 bodies take about a second.
    """
    rows = [r for r in store.unscreened(limit=limit)]
    bodies = store.description_map([r["id"] for r in rows])
    counts = {"blocked": 0, "clear": 0}
    blocked: list[dict[str, Any]] = []
    for row in rows:
        body = bodies.get(row["id"])
        if not body:
            continue
        result = prescreen_job(store, row, rules=rules, description=body)
        counts["blocked" if result["outcome"] == "blocked" else "clear"] += 1
        if result["outcome"] == "blocked":
            blocked.append({**result, "title": row["job"].get("title"), "company": row["job"].get("company")})
    return {"counts": counts, "blocked": blocked}

"""Rule-based filtering on top of hiring.cafe's own search filters.

Each rule returns a rejection reason string, or None when the job passes.
Rules are configured under the `rules` key of setup/search.json.

Title keywords are matched by `jobFilter.title_keywords`, which supports the
`word:` / `stem:` / `" + "` forms; see that module for the semantics.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timezone
from functools import lru_cache
from typing import Any, Callable, Optional

from jobFilter import title_keywords
from jobFilter.models import Job

Rule = Callable[[Job, dict[str, Any]], Optional[str]]


# Compiling a keyword list builds one regex per anchored entry, so it is cached
# across the jobs of a scan rather than redone per job. Keyed on the list itself:
# `rules` is re-read from config per call and the lists are small.
@lru_cache(maxsize=32)
def _compiled(words: tuple[Any, ...], positive: bool) -> tuple[tuple[str, Any], ...]:
    return title_keywords.compile_list(words, positive=positive)


def _countries(job: Job, rules: dict) -> Optional[str]:
    req = rules.get("require_countries")
    if req and not set(job.countries) & set(req):
        return f"country {job.countries or '?'} not in {req}"
    return None


def _categories(job: Job, rules: dict) -> Optional[str]:
    req = rules.get("require_categories")
    # An unknown category is not a mismatch, the same way _max_yoe passes a job
    # whose min_yoe the posting never stated. Sources that carry a category
    # taxonomy (hiring.cafe, Simplify) are still held to the list; a direct
    # employer board has no taxonomy at all -- every department is on one board
    # -- so there the title rules are the role filter.
    if req and job.category is not None and job.category not in req:
        return f"category '{job.category}'"
    return None


def _title_include(job: Job, rules: dict) -> Optional[str]:
    # An empty list is "no positive constraint", not "match nothing": an
    # exclude-only title filter is a legitimate configuration.
    compiled = _compiled(tuple(rules.get("title_include") or []), True)
    if compiled and not title_keywords.any_match(compiled, job.title):
        return "title lacks include keyword"
    return None


def _title_exclude(job: Job, rules: dict) -> Optional[str]:
    hit = title_keywords.first_match(_compiled(tuple(rules.get("title_exclude") or []), False), job.title)
    return f"title contains '{hit}'" if hit else None


def _companies(job: Job, rules: dict) -> Optional[str]:
    """Drop an employer outright, by name.

    The clearance rule below reads a metadata field that only hiring.cafe and
    Simplify fill in, so a defense contractor arriving through ApplyGuy or
    SpeedyApply -- where the feed carries nothing but title, company, location
    and date -- passes every rule and reaches the list. Screening catches it
    from the posting text, but screening is the paid step. For an employer
    whose postings are reliably citizenship-only, the name alone is enough.

    Matching is on the folded company name with the same `word:` / `stem:`
    forms as the title rules, so "RTX" cannot hit "Rtx Analytics" by accident
    while "lockheed" still covers every Lockheed Martin business unit.
    """
    hit = title_keywords.first_match(_compiled(tuple(rules.get("exclude_companies") or []), False), job.company)
    return f"company '{hit}'" if hit else None


# Seniority the plain title_exclude words cannot express. "staff" as a keyword
# would also drop "Member of Technical Staff", the ordinary engineer title at
# OpenAI and Anthropic; and "II" is mid-level at Amazon ("Software Dev Engineer
# II") but a real new-grad level elsewhere ("Software Engineer II, Early Career",
# "Software Engineer II New College Grad - Master's"), so it is dropped only when
# nothing in the title says the role is for someone starting out.
_ALWAYS_SENIOR = re.compile(
    r"\b(?:(?<!technical )staff|iii|iv|architect|head of|distinguished|fellow)\b|\bstaff\+", re.I)
# Senior unless the title also opens the role to someone starting out:
# "Software Engineer - Associate or Experienced", "Entry to Mid-Level Engineer".
_SENIOR_UNLESS_ENTRY = re.compile(r"\b(?:experienced|mid[- ]?level|mid[- ]?senior|(?:ii|2))\b", re.I)
_ENTRY_OR_RANGE = re.compile(r"\b(?:i|1)\s*(?:/|or|-|–|to)\s*(?:level\s+)?(?:ii|2)\b|\bentry\b", re.I)


def _seniority(job: Job, rules: dict) -> Optional[str]:
    if not rules.get("exclude_senior_titles"):
        return None
    title = job.title or ""
    hit = _ALWAYS_SENIOR.search(title)
    if hit:
        return f"title is senior: '{hit.group(0)}'"
    from jobFilter.scoring import titled_early_career
    hit = _SENIOR_UNLESS_ENTRY.search(title)
    if hit and not _ENTRY_OR_RANGE.search(title) and not titled_early_career(title):
        return f"title is senior without an early-career signal: '{hit.group(0)}'"
    return None


def _discipline(job: Job, rules: dict) -> Optional[str]:
    """Drop "Mechanical Engineer", "Plumbing Engineer", "Bodyweld Engineer".

    title_include keeps any title with "engineer" in it, so at registry scale a
    large share of what passes is another discipline. The ranking already scores
    these 0 for role; this makes the same call a rule, so they never reach the list.
    """
    if not rules.get("exclude_other_disciplines"):
        return None
    from jobFilter.scoring import _role_points
    points, why = _role_points(job.title or "")
    return "title is another discipline" if points == 0 else None


def experience_limit(title: str, rules: dict) -> Optional[float]:
    """The years-of-experience ceiling that applies to one posting.

    Two tiers, because the same number means different things depending on the
    title. "Deep Learning Software Engineer - New College Grad 2027" asking for
    "2+ years" is a floor internships and coursework satisfy; a plain "Software
    Engineer" asking for the same is not addressed to a new graduate. The
    second tier is still bounded -- "Electrical Component Engineer I" wanting
    five years is not a new-grad role whatever its title says.
    """
    limit = rules.get("max_min_yoe")
    if limit is None:
        return None
    from jobFilter.scoring import titled_early_career
    if titled_early_career(title):
        return rules.get("max_min_yoe_titled_new_grad", limit)
    return limit


def _max_yoe(job: Job, rules: dict) -> Optional[str]:
    limit = experience_limit(job.title, rules)
    if limit is not None and job.min_yoe is not None and job.min_yoe > limit:
        return f"requires {job.min_yoe} yoe > {limit}"
    return None


def _clearance(job: Job, rules: dict) -> Optional[str]:
    if rules.get("exclude_security_clearance") and job.security_clearance not in (None, "None"):
        return f"security clearance: {job.security_clearance}"
    return None


def _published_millis(job: Job) -> Optional[float]:
    """Epoch millis for the posting, falling back to parsing `published_at`.

    hiring.cafe -- the largest source -- sends a publish date but no millis
    field, so a rule reading only `published_millis` was blind to it and let
    through postings first published years earlier that the site had merely
    re-fetched. The ISO string is already stored; parsing it is enough.
    """
    if job.published_millis:
        return float(job.published_millis)
    if not job.published_at:
        return None
    try:
        dt = datetime.fromisoformat(job.published_at.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp() * 1000


def names_a_future_year(title: str, now: Optional[datetime] = None) -> bool:
    """Does the title name a year that has not arrived yet?

    "April 2027 - Leap Software Engineer", posted in August 2026. This is not a
    seniority signal and says nothing about who the role is for -- it is an
    age signal, and a decisive one: a posting advertising a date in the future
    cannot be the stale 2015 re-crawl the age window exists to drop.
    """
    year = (now or datetime.now(timezone.utc)).year
    return any(int(found) > year for found in re.findall(r"\b(20\d\d)\b", title or ""))


def age_limit_hours(title: str, rules: dict) -> Optional[float]:
    """How old a posting may be, which also depends on the title.

    A new-graduate programme is advertised months ahead of its start -- Fidelity
    posted "April 2027 - Leap Software Engineer" in August 2026 -- so the window
    that keeps the aggregators' re-crawled 2015 listings out also throws away
    exactly the roles being looked for. An ordinary posting that old is stale.
    """
    hours = rules.get("max_age_hours")
    if hours is None:
        return None
    from jobFilter.scoring import titled_early_career
    if titled_early_career(title) or names_a_future_year(title):
        return rules.get("max_age_hours_titled_new_grad", hours)
    return hours


def _max_age(job: Job, rules: dict) -> Optional[str]:
    hours = age_limit_hours(job.title, rules)
    millis = _published_millis(job) if hours else None
    if hours and millis:
        age_h = (time.time() * 1000 - millis) / 3_600_000
        if age_h > hours:
            return f"posted {age_h:.0f}h ago > {hours}h"
    return None


RULES: list[Rule] = [_countries, _categories, _companies, _title_include, _title_exclude, _seniority, _discipline,
                     _max_yoe, _clearance, _max_age]


def worth_storing(reason: str) -> bool:
    """Whether a rejected posting is worth keeping a row for.

    Every rejected posting used to be stored with its reason, which was useful
    at a few hundred a scan: the rows are what `filter_reason` audits read, and
    they keep a posting from being re-reported as new every run. With the board
    registry switched on a scan sees hundreds of thousands of postings, almost
    all of them rejected on the title alone -- a nurse manager at a hospital
    board is not a filtering decision anyone will ever review, and storing it
    would grow the database by orders of magnitude for nothing.

    So title rejections are dropped and every other reason is kept: country,
    experience, clearance, company and age rejections are the ones worth
    auditing, and they are a small fraction of the volume.
    """
    return not reason.startswith(("title lacks", "title contains", "title is"))


def apply_rules(jobs: list[Job], rules: dict[str, Any]) -> tuple[list[Job], list[tuple[Job, str]]]:
    """Split jobs into (kept, [(job, reason), ...]). Also dedups within the batch."""
    kept: list[Job] = []
    rejected: list[tuple[Job, str]] = []
    seen: set[tuple[str, str]] = set()
    for job in jobs:
        identity = (job.via, job.id)
        if identity in seen:
            rejected.append((job, "duplicate in batch"))
            continue
        seen.add(identity)
        reason = next((r for rule in RULES if (r := rule(job, rules))), None)
        if reason:
            rejected.append((job, reason))
        else:
            kept.append(job)
    return kept, rejected


def enrich_experience(jobs: list[Job], rules: dict[str, Any],
                      fetch_text: Callable[[dict[str, Any]], str],
                      log: Callable[[str], None] = lambda s: None) -> tuple[list[Job], list[tuple[Job, str]]]:
    """Second pass for sources without seniority metadata.

    For jobs from `rules.infer_yoe_from_description` (default: startup.jobs) whose
    min_yoe is unknown, read the description, infer the minimum years of
    experience, then re-apply the experience rule. Jobs from
    `rules.require_stated_yoe` that still state nothing are dropped.
    """
    infer_for = set(rules.get("infer_yoe_from_description", ["startupjobs"]) or [])
    require_for = set(rules.get("require_stated_yoe", ["startupjobs"]) or [])
    kept: list[Job] = []
    rejected: list[tuple[Job, str]] = []
    from jobFilter.descriptions import infer_min_yoe

    # With the board registry on, a scan reaches this step with thousands of
    # postings whose body is a separate request each (Ashby's arrive inline;
    # Greenhouse's do not). Serially that is the longest part of a scan, so the
    # bodies are fetched up front in parallel, under the same rate ceiling the
    # board requests use. The rule itself still runs in order.
    needed = [j for j in jobs if j.via in infer_for and j.min_yoe is None]
    texts: dict[str, str] = {}
    if needed:
        from jobFilter import board_registry
        def read(job: Job) -> tuple[str, str]:
            try:
                return job.id, fetch_text({"id": job.id, "job": job.to_dict()})
            except Exception as e:
                log(f"    description for {job.id}: {type(e).__name__}: {e}")
                return job.id, ""
        texts = dict(board_registry.fetch_all(
            needed, read,
            concurrency=int(rules.get("description_concurrency", 6)),
            rate_per_second=float(rules.get("description_rate_per_second", 8))))

    for job in jobs:
        if job.via in infer_for and job.min_yoe is None:
            text = texts.get(job.id, "")
            yoe, ng = infer_min_yoe(text)
            if yoe is not None:
                job.min_yoe = yoe
                job.seniority = job.seniority or ("No Prior Experience Required" if yoe <= 1 else "Mid Level")
                job.raw = {**job.raw, "inferred_yoe": yoe, "new_grad_phrase": ng}
            reason = _max_yoe(job, rules)
            if reason:
                rejected.append((job, reason)); continue
            if job.min_yoe is None and job.via in require_for:
                rejected.append((job, "experience not stated in posting")); continue
        kept.append(job)
    return kept, rejected

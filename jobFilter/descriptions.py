"""Plain-text job descriptions without an LLM, where an ATS exposes JSON.

Used by the screening step and by the experience inference for sources that
carry no seniority metadata (startup.jobs).
"""
from __future__ import annotations

import json
import re
import urllib.parse
from typing import Any, Optional

from jobFilter.http_client import requests

from jobFilter.hiringcafe import HiringCafeClient, html_to_text


def _get_json(url: str, **kw) -> Any:
    r = requests.get(url, impersonate="chrome", timeout=60, headers={"accept": "application/json"}, **kw)
    r.raise_for_status()
    return r.json()


# ----- generic fallbacks ----------------------------------------------------------
# Measured 2026-11-30 over the 287 postings this install could not read: a third
# were simply never read (the adapters below handle them, the scan just never ran
# the pre-screen), and most of the rest are ordinary server-rendered pages on
# ATSs too small to each deserve an adapter -- iCIMS, amazon.jobs, JazzHR,
# Breezy. Two generic layers cover those. What they cannot cover is a
# JavaScript-rendered board (UltiPro, Oracle Recruiting, Dover render ~300
# characters of shell), which needs a browser and is left unread.
_NON_CONTENT = re.compile(r"(?is)<(script|style|noscript|svg|template|iframe)\b[^>]*>.*?</\1>")
# A posting page carries at least this much visible text. Below it the response
# is an empty single-page-app shell, and storing its chrome as the description
# would both hide the job from a later retry and pollute the resume match.
_MIN_PAGE_TEXT = 1200
# Wording a job posting has and a careers landing or search page does not.
_CUES = ("responsibilit", "qualification", "requirement", "what you", "you will", "you'll",
         "preferred", "minimum", "about the role", "job description",
         "years of experience", "bachelor", "degree in")


def _looks_like_posting(text: str) -> bool:
    low = text.lower()
    return any(cue in low for cue in _CUES)


def _page(url: str) -> str:
    r = requests.get(url, impersonate="chrome", timeout=60)
    r.raise_for_status()
    return r.text


def jsonld_description(html: str) -> str:
    """The description from a schema.org JobPosting block, or "".

    Google's job-posting markup is near-universal because employers want the
    listing indexed, so this one reader covers Workday, Jobvite, Apple and an
    unbounded tail of boards with no API at all.
    """
    for block in re.findall(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S | re.I):
        try:
            items = json.loads(block)
        except ValueError:
            continue
        for it in (items if isinstance(items, list) else [items]):
            if isinstance(it, dict) and it.get("@type") == "JobPosting" and it.get("description"):
                return html_to_text(it["description"])
    return ""


def _generic(url: str) -> str:
    """Last resort: the posting's own page, read as a page."""
    if not url.startswith(("http://", "https://")):
        return ""
    html = _page(url)
    found = jsonld_description(html)
    if found.strip():
        return found
    text = html_to_text(_NON_CONTENT.sub(" ", html)).strip()
    # Navigation and footers come along. That is tolerable: the restriction
    # patterns are matched per sentence and the matched sentence is stored as
    # inspectable evidence, so chrome cannot silently reject a job. What is not
    # tolerable is storing a *different* page as this job's description -- an
    # aggregator sometimes carries a board's search URL rather than a posting
    # URL, and that page is all chrome. Measured on this install's own backlog,
    # the two tests below separate them cleanly: a board search page scored
    # 2,046 characters and 0 cues, real postings 1,600-6,700 characters and 1-10.
    return text if len(text) >= _MIN_PAGE_TEXT and _looks_like_posting(text) else ""


def fetch_description(row: dict[str, Any]) -> str:
    """Best-effort plain-text description; empty string when no server-side path exists."""
    job = row["job"]
    url = job.get("apply_url") or ""
    parsed = urllib.parse.urlparse(url)
    # YC's careers board loads job details separately, including a visa sidebar
    # that HiringCafe's description-only API drops. Prefer the original posting.
    if parsed.hostname in {"www.ycombinator.com", "ycombinator.com"} and parsed.path.rstrip("/") == "/careers":
        job_id = urllib.parse.parse_qs(parsed.query).get("job_id", [""])[0]
        if job_id.isdigit():
            try:
                r = requests.get(f"https://www.workatastartup.com/embed/y-combinator/jobs/{job_id}",
                                 impersonate="chrome", timeout=60, headers={"X-Page-Url": url})
                r.raise_for_status()
                posting = r.json()["job"]
                if str(posting["id"]) != job_id or not posting.get("description"):
                    raise ValueError("YC job details missing or mismatched")
                visa = posting.get("pretty_sponsors_visa") or "Not specified"
                return f"YC Visa Sponsorship: {visa}\n\n" + html_to_text(posting["description"])
            except Exception:
                # Do not silently replace an unverified original with aggregator text.
                return "YC Visa Sponsorship: verification unavailable\nFetch the original apply URL, including its visa sidebar."
    try:
        found = _from_ats(job, url, row["id"])
    except Exception:
        found = ""
    if found.strip():
        return found
    try:
        return _generic(url)
    except Exception:
        return ""


def _from_ats(job: dict[str, Any], url: str, job_id: str) -> str:
    """The posting from the ATS's own JSON, or "" to fall through to `_generic`."""
    if job.get("via") == "hiringcafe":
        return HiringCafeClient().job_description_text(job_id)
    m = re.match(r"https://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)/job/(.+?)(?:\?|$)", url, re.I)
    if m:  # Workday: same path under /wday/cxs/<tenant>/<site>/job/...
        tenant, wd, site, rest = m.groups()
        d = _get_json(f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/job/{rest}")
        return html_to_text((d.get("jobPostingInfo") or {}).get("jobDescription") or "")
    m = re.search(r"greenhouse\.io/([^/?#]+)/jobs/(\d+)", url)
    if m:
        d = _get_json(f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}")
        return html_to_text(urllib.parse.unquote(d.get("content") or "").replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&"))
    m = re.search(r"jobs\.lever\.co/([^/?#]+)/([0-9a-f-]{36})", url)
    if m:
        d = _get_json(f"https://api.lever.co/v0/postings/{m.group(1)}/{m.group(2)}")
        return html_to_text(d.get("description") or "") + "\n" + "\n".join(html_to_text(x.get("content") or "") for x in d.get("lists") or [])
    m = re.search(r"jobs\.smartrecruiters\.com/([^/?#]+)/(\d+)", url)
    if m:
        d = _get_json(f"https://api.smartrecruiters.com/v1/companies/{m.group(1)}/postings/{m.group(2)}")
        secs = (d.get("jobAd") or {}).get("sections") or {}
        return "\n\n".join(html_to_text(v.get("text") or "") for v in secs.values() if isinstance(v, dict))
    m = re.search(r"jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})", url)
    if m:
        d = _get_json(f"https://api.ashbyhq.com/posting-api/job-board/{m.group(1)}?includeCompensation=true")
        for jp in d.get("jobs") or []:
            if jp.get("id") == m.group(2):
                return jp.get("descriptionPlain") or html_to_text(jp.get("descriptionHtml") or "")
        return ""  # the id is gone from the board: the posting is closed
    m = re.search(r"apply\.workable\.com/([^/?#]+)/j/([0-9A-Za-z]+)", url)
    if m:  # the apply page is a single-page app; its own API is not
        d = _get_json(f"https://apply.workable.com/api/v2/accounts/{m.group(1)}/jobs/{m.group(2)}")
        return html_to_text(d.get("description") or "") + "\n" + html_to_text(d.get("requirements") or "")
    m = re.search(r"https://([a-z0-9-]+)\.bamboohr\.com/careers/(\d+)", url, re.I)
    if m:
        d = _get_json(f"https://{m.group(1)}.bamboohr.com/careers/{m.group(2)}/detail")
        return html_to_text(((d.get("result") or {}).get("jobOpening") or {}).get("description") or "")
    # startup.jobs and everything else: JobPosting markup, then the page itself.
    return ""


# ----- stated sponsorship refusals -------------------------------------------------
# Phrase list ported from career-ops scan.mjs `visaRefusalPhrases()` (MIT), which
# measured it over 7,168 public Greenhouse/Ashby/Lever postings on 2026-11-19.
#
# This only catches a posting that SAYS it will not sponsor. It can never catch
# the other reason a screening lands on "unlikely" -- a company with no H-1B
# filing history -- because that needs a web search, not a regex. Backtested
# against this install's own first 40 screenings it matched 2, so treat it as a
# small saving on an explicit subset, not as a replacement for screening.
def _refusal_phrases() -> tuple[str, ...]:
    sponsorship = ("sponsorship", "visa sponsorship", "work visa sponsorship")
    any_sponsorship = sponsorship + ("company sponsorship", "employer sponsorship")
    cross = lambda prefixes, objects: [f"{p} {o}" for p in prefixes for o in objects]
    phrases = cross(
        [f"{neg} {verb}"
         for neg in ("not", "n't", "unable to", "not able to", "not currently able to", "not in a position to")
         for verb in ("offer", "provide", "support", "sponsor")],
        sponsorship)
    # "work authorization that does not require sponsorship", "must not require
    # visa sponsorship now or in the future". Only in these framings: a bare
    # "not require sponsorship" would also drop "we sponsor visas and welcome
    # those who do not require sponsorship", which is an offer, not a refusal.
    phrases += cross(
        [f"{a} that does not require" for a in ("authorization", "authorisation")]
        + [f"{a} that doesn't require" for a in ("authorization", "authorisation")]
        + ["must not require", "must not now or in the future require",
           "does not require", "will not require"],
        any_sponsorship)
    phrases += cross(("without requiring", "without needing", "without the need for"), any_sponsorship)
    phrases += [
        "without visa sponsorship", "without sponsorship",
        "not eligible for sponsorship", "not eligible for visa sponsorship",
        "ineligible for sponsorship", "ineligible for visa sponsorship",
        "sponsorship is not offered", "sponsorship not offered",
        "sponsorship is not provided", "sponsorship not provided",
        "sponsorship is not available", "sponsorship not available",
        "sponsorship will not be offered", "sponsorship will not be provided",
        "sponsorship cannot be offered", "sponsorship cannot be provided",
        "not sponsoring for work authorization", "not sponsoring work visas",
        "cannot sponsor", "can not sponsor", "unable to sponsor", "do not sponsor",
        "does not sponsor", "will not sponsor", "no visa sponsorship",
    ]
    return tuple(dict.fromkeys(phrases))


REFUSAL_PHRASES = _refusal_phrases()
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?;])\s+|\n+")


def _fold(text: str) -> str:
    """Lowercase, straighten curly apostrophes so "n't" covers "can't"/"won't"."""
    return re.sub(r"\s+", " ", (text or "").replace("’", "'").replace("‘", "'").lower())


# The phrase list above needs the exact words in the exact order, and employers
# pad the middle: "will not be PROVIDING visa sponsorship", "ineligible for
# EMPLOYMENT visa sponsorship", "without the need for CURRENT OR FUTURE
# EMPLOYMENT-BASED visa sponsorship", "will not provide IMMIGRATION
# sponsorship". Audited 2026-12-04 over the 1,237 postings this install had read
# and cleared: about 30 stated a refusal in a wording the list missed. These
# patterns allow a short gap between the negation and "sponsor", or between
# "sponsor" and a following negation, inside one sentence.
_NEGATION = r"(?:not|n't|no|unable|cannot|never|ineligible|without)"
_REFUSAL_RX = re.compile(
    # negation, then sponsor: "does not and will not provide immigration related sponsorship"
    rf"\b{_NEGATION}\b[^.?!]{{0,70}}\bsponsor|"
    # sponsor, then negation: "work sponsorship for this position may not be available"
    r"\bsponsorship\b[^.?!]{0,60}\b(?:is|are|will|may|can|be)\s+(?:not|n't|unavailable)\b|"
    r"\bsponsorship\b[^.?!]{0,60}\b(?:isn't|won't|cannot|can't)\b|"
    # temporary statuses named and then refused: "Individuals with temporary visas
    # such as E, F-1 (including those with OPT or CPT) ... are not eligible for hire"
    r"\b(?:f-?1|opt|cpt|temporary visas?|h-?1b?)\b[^.?!]{0,200}\b(?:not eligible|ineligible|will not be considered|cannot be considered)|"
    # "may not be able to employ candidates who have ... certain U.S. visa categories"
    r"not be able to (?:employ|hire)[^.?!]{0,120}\bvisa|"
    # an authorization OPT can never be: permanent, indefinite, unrestricted
    r"\bauthori[sz](?:ation|ed)\b[^.?!]{0,100}\b(?:permanently|indefinitely)\b|"
    r"\b(?:indefinite|unrestricted|permanent)\s+(?:u\.?\s?s\.?\s+)?work\s+authori[sz]ation",
    re.I)
# A sentence that offers sponsorship, or limits a refusal to some candidates, is
# not a refusal even when it contains a negation: "We do sponsor visas! However,
# we aren't able to sponsor visas for every role and every candidate."
_OFFER_RX = re.compile(
    r"\b(?:we|will|do|does|can|happy to|able to)\s+(?:also\s+)?sponsor(?!ship)\b(?![^.?!]{0,10}\bnot\b)|"
    r"\bsponsorship\s+(?:is\s+|may be\s+|will be\s+|can be\s+)?(?:available|offered|provided|supported)\b|"
    r"\b(?:opt|cpt|f-?1)\b[^.?!]{0,30}\b(?:is|are)\s+(?:supported|welcome|accepted)|"
    r"\blimited\b[^.?!]{0,30}sponsorship|case[- ]by[- ]case|"
    # a summary saying the posting is silent: "does not specify a ... visa sponsorship policy"
    r"\b(?:specify|specified|mention|mentioned|details|information)\b|"
    r"\bfor every (?:role|candidate|position)|"
    # benefit and event boilerplate that happens to say "sponsored"
    r"sponsored (?:retirement|401|403|life|events?|insurance|plans?|benefits?|volunteer)|"
    r"(?:executive|training|conference|corporate) sponsor", re.I)
# Whatever a sentence says about sponsorship, it must say it about immigration:
# "we do not sponsor events" and "no executive sponsor" are not refusals.
_IMMIGRATION_CONTEXT = re.compile(
    r"visa|immigra|h-?1b|work authori[sz]|authori[sz]ed to work|employment[- ]based|"
    r"sponsorship|sponsor (?:you|candidates|applicants|individuals|employees|for work)|"
    r"\bf-?1\b|\bopt\b|\bcpt\b|green card|right to work|legally", re.I)


def stated_refusal(text: str) -> Optional[str]:
    """The sentence in which the posting states it will not sponsor, or None.

    The matched SENTENCE is returned rather than a boolean so the decision can
    be shown as evidence and checked by hand: this is used to skip a paid
    screening, and an unexplained rejection is worse than the money it saves.

    Application-form questions ("Will you now or in the future require
    sponsorship?") are skipped: asking is not refusing.
    """
    if not text:
        return None
    for sentence in _SENTENCE_SPLIT.split(text):
        folded = _fold(sentence)
        if not folded or folded.rstrip(" *").endswith("?"):
            continue
        if "sponsor" in folded and any(p in folded for p in REFUSAL_PHRASES):
            return " ".join(sentence.split())[:300]
        if (_IMMIGRATION_CONTEXT.search(folded) and _REFUSAL_RX.search(folded)
                and not _OFFER_RX.search(folded)):
            return " ".join(sentence.split())[:300]
    return None


# ----- years-of-experience inference -----------------------------------------------
_YOE = re.compile(r"(\d{1,2})\s*(?:\+|\s*(?:-|–|to)\s*\d{1,2})?\s*\+?\s*(?:years?|yrs?)\b[^.\n]{0,60}?\bexperience"
                  r"|experience[^.\n]{0,60}?\b(\d{1,2})\s*\+?\s*(?:years?|yrs?)\b", re.I)
_NEW_GRAD = re.compile(r"new\s*grad|recent(?:ly)?\s*graduat|entry[- ]level|early[- ]career|no (?:prior )?experience(?: required| necessary)?"
                       r"|0\s*(?:-|–|to)\s*[12]\s*(?:years?|yrs?)|university graduate|graduating (?:in|by|class of)|class of 20\d\d", re.I)


def infer_min_yoe(text: str) -> tuple[Any, bool]:
    """Return (min years of experience or None, new_grad_phrase_found).

    Takes the smallest number that appears next to the word "experience"; a
    new-grad phrase forces 0. None when the text states nothing.
    """
    if not text:
        return None, False
    ng = bool(_NEW_GRAD.search(text))
    years = [int(a or b) for a, b in _YOE.findall(text)]
    years = [y for y in years if y <= 20]
    if ng:
        return 0, True
    return (min(years) if years else None), False

"""A free, local score for every job, so a big list can be read best-first.

With the board registry switched on, a scan sees hundreds of thousands of postings and
the rules keep hundreds. The rules answer "could I apply?"; they cannot answer "which
of these should I read first?", and tightening them to make the list shorter throws
away the coverage the registry was added for. So nothing is tightened: everything that
passes is scored, and the list is read in score order.

Two scores, not one, because they answer different questions and a single blended
number hides which one is low:

  **Eligible, 100** -- can she get it at all?
      visa          45  Screening verdict, else the employer's cached H-1B history,
                        else what the source says. Silence scores in the middle: most
                        postings say nothing, and that is not evidence against.
      level         30  Does a new graduate qualify? Title signals and any stated minimum.
      requirements  25  What only the body states: a doctorate requirement, or an
                        internship that requires going back to school afterwards.

  **Match, 100** -- is it the right job for her?
      role          40  Is this actually software / ML / data? A bare "engineer" in a
                        title also matches mechanical, manufacturing and field
                        engineering -- the biggest source of noise at registry scale.
      stack         60  Overlap with her resume's vocabulary, scored once per resume
                        version, best one wins. That comparison also answers "send the
                        SDE one or the MLE one?".

A posting that states a bar is not scored low, it is gone: the search rules drop it
and the free pre-screen marks it Not suitable. So a low eligibility here means "nobody
has checked yet", which is exactly what the paid AI review resolves.

`explain()` returns the points and a sentence per part, because a ranking nobody can
check is a ranking nobody will trust.
"""
from __future__ import annotations

import json
import re
import time
import zlib
from pathlib import Path
from typing import Any, Optional

from jobFilter.descriptions import infer_min_yoe

ROOT = Path(__file__).resolve().parent.parent
RESUME_DIR = ROOT / "setup" / "resume"
TERMS_CACHE = ROOT / "data" / "profile" / "resume_terms.json"

# ----- role class -------------------------------------------------------------------
# A title is read in four passes: the titles she is actually looking for, then the
# wider software/ML/data family, then a non-software engineering discipline, then a
# bare "engineer"/"developer".
#
# The first two are separate because "is this software?" and "is this the job I
# want?" are different questions, and one pass was answering both: a Site
# Reliability Engineer and a Software Engineer scored identically, so the ranking
# could only ever separate them on resume overlap, where an SRE posting full of
# Kubernetes and Python looks just as good. "Software Engineer", "AI Engineer",
# "Machine Learning Engineer" and "Forward Deployed Engineer" are the titles she
# searches for; data science, SRE, security and quantitative roles are adjacent --
# worth keeping in the list, not worth tying with a core title.
_CORE_ROLE = re.compile(
    r"\b(software\s+(engineer|engineering|developer|development|dev)|"
    r"engineer,?\s+software|swe\b|sde\b|sdet\b|mle\b|"
    r"a\.?i\.?\s+engineer|artificial intelligence engineer|"
    r"(machine learning|ml|mle)\s+engineer(ing)?|"
    r"(llm|genai|gen ai|deep learning|nlp|computer vision)\s+engineer|"
    r"forward[- ]deployed\s+(software\s+)?engineer|"
    r"full[- ]?stack\s+(engineer|developer)|"
    r"back[- ]?end\s+(engineer|developer)|"
    r"front[- ]?end\s+(engineer|developer)|"
    r"member of (the )?technical staff)", re.I)
_SOFTWARE = re.compile(
    r"\b(software|swe\b|sde\b|full[- ]?stack|back[- ]?end|front[- ]?end|web|mobile|ios|android|"
    r"platform|infrastructure|infra|devops|site reliability|sre\b|cloud|distributed systems|"
    r"compiler|systems software|embedded software|firmware|security engineer|data engineer|"
    r"machine learning|ml engineer|ml\b|ai engineer|ai\b|artificial intelligence|deep learning|llm|nlp|"
    r"computer vision|research engineer|research scientist|applied scientist|data scientist|"
    r"technical staff|"
    r"data science|quantitative|algorithm|robotics software|programmer|developer)\b", re.I)
_OTHER_DISCIPLINE = re.compile(
    r"\b(mechanical|manufacturing|industrial|civil|structural|chemical|biomedical|aerospace structures|"
    r"water|wastewater|environmental|process|packaging|quality|facilities|maintenance|hvac|"
    r"electrical engineer|hardware engineer|avionics|rf engineer|optical|materials|geotechnical|"
    r"mining|petroleum|nuclear|automotive|plant|field service|sales|account|marketing|recruit|"
    r"accounting|finance manager|nurse|clinical|teacher|driver|technician)\b", re.I)
# Software titles in a specialty her resume does not show: backend, full-stack and
# AI/ML work are what both resumes are about; firmware, embedded, test and
# hardware-adjacent roles are software, but a weaker fit than the title suggests.
_OFF_PROFILE = re.compile(
    r"\b(embedded|firmware|fpga|asic|rtos|bsp|kernel|driver|hardware|test|qa|quality|sdet|validation|"
    r"verification|salesforce|servicenow|sap|pega|oracle|mainframe|cobol|"
    r"ios|android|mobile|game|gameplay|unity)\b", re.I)
_AMBIGUOUS = re.compile(r"\b(engineer|engineering|developer|scientist|analyst)\b", re.I)

# ----- new-grad signals -------------------------------------------------------------
_NEW_GRAD_TITLE = re.compile(
    r"\b(new ?grad(uate)?|university|campus|college|entry[- ]level|early career|"
    r"intern|internship|co-?op|associate|junior|jr\.?|apprentice|rotational|"
    r"(engineer|developer|scientist|analyst)\s+(i|1)\b|\b20\d\d (grad|intern|summer))\b", re.I)
# "(?<!technical )staff" so "Member of Technical Staff" -- the ordinary engineer
# title at OpenAI, Anthropic and Perplexity -- is not read as a staff-level role,
# while "Staff+ Software Engineer" and "Staff 1 Software Engineer" still are.
_SENIOR_WORD = re.compile(r"\b(senior|(?<!technical )staff|principal|lead|manager|director|head of|architect)\b", re.I)
_SENIOR_TITLE = re.compile(r"\b(senior|(?<!technical )staff|principal|lead|manager|director|head of|architect|iii|iv|\bii\b)\b", re.I)


def titled_early_career(title: str) -> bool:
    """Does the title itself say the role is for someone starting out?

    Used to decide whether a stated experience minimum is disqualifying. A
    posting titled "... - New College Grad 2027" that then asks for "2+ years"
    is the normal way employers write a floor that internships and coursework
    satisfy; one titled plainly "Software Engineer" that asks for the same is
    not addressed to a new graduate at all.

    A seniority *word* contradicts the title and wins. A level *numeral* does
    not: "Software Engineer II New College Grad - Master's" is a real posting,
    and the explicit phrase is the more deliberate of the two signals.
    """
    title = title or ""
    return bool(_NEW_GRAD_TITLE.search(title)) and not _SENIOR_WORD.search(title)

_STOPWORDS = set("""a an the and or of to in for with on at by from as is are be been we you your our их
their this that these those will would can could should may might must have has had do does did not no
if then than so such about into over under more most other some any each few many much both all own same
work working job role position team teams company companies experience experiences year years new using use
used skills skill ability able strong excellent good great help helping build building develop developing
support supporting including include includes etc per via within across while during between also just
like well based across make makes making take takes end ends full time day days week weeks month months
""".split())
_TOKEN = re.compile(r"[A-Za-z][A-Za-z+#.\-]{1,}")


def _tokens(text: str) -> set[str]:
    out = set()
    words = [w.lower().strip(".-") for w in _TOKEN.findall(text or "")]
    words = [w for w in words if len(w) > 1 and w not in _STOPWORDS]
    out.update(words)
    out.update(f"{a} {b}" for a, b in zip(words, words[1:]))   # bigrams: "machine learning"
    return out


def resume_vocabularies(refresh: bool = False) -> dict[str, list[str]]:
    """{resume version: its vocabulary}, one entry per PDF in setup/resume, cached.

    Kept per version rather than pooled so a posting can be matched against the SDE
    resume and the MLE resume separately: the better of the two is both this job's
    match score and the answer to "which resume do I send?". That question used to be
    answered from the title alone (`profile.job_resume`), which calls anything with
    "AI" in its title an ML job and everything else SDE.

    Empty when no resume can be read: the match score is then 0 for everything, which
    costs ranking quality but never breaks a scan.
    """
    if not refresh:
        try:
            cached = json.loads(TERMS_CACHE.read_text())
            if cached.get("files") == _resume_signature():
                return cached["vocabularies"]
        except (FileNotFoundError, ValueError, KeyError):
            pass
    from jobFilter.profile import file_version
    out: dict[str, set[str]] = {}
    try:
        import pymupdf                      # bundled with the apply engine's deps
        for pdf in sorted(RESUME_DIR.glob("*.pdf")):
            with pymupdf.open(pdf) as doc:
                text = "\n".join(page.get_text() for page in doc)
            out.setdefault(file_version(pdf), set()).update(t for t in _tokens(text) if len(t) > 2)
    except Exception:
        return {}
    vocabularies = {version: sorted(terms) for version, terms in out.items()}
    TERMS_CACHE.parent.mkdir(parents=True, exist_ok=True)
    TERMS_CACHE.write_text(json.dumps({"files": _resume_signature(), "vocabularies": vocabularies}))
    return vocabularies


def resume_terms(refresh: bool = False) -> list[str]:
    """Every resume's vocabulary pooled, for callers that do not care which version."""
    return sorted({t for terms in resume_vocabularies(refresh).values() for t in terms})


def _resume_signature() -> list[list[Any]]:
    return sorted([p.name, int(p.stat().st_mtime)] for p in RESUME_DIR.glob("*.pdf")) if RESUME_DIR.is_dir() else []


def _role_points(title: str) -> tuple[int, str]:
    title = title or ""
    # A seniority word in the title is handled by the level score, not here, so a
    # "Senior Software Engineer" still reads as a core role and is ruled out there.
    if _CORE_ROLE.search(title):
        off = _OFF_PROFILE.search(title)
        if off:
            return 26, f"Software role, but {off.group(0).lower()} work your resume does not show"
        return 40, "Core role: software / AI / ML engineer"
    if _SOFTWARE.search(title):
        return 30, "Adjacent technical role, not a software or AI engineer title"
    if _OTHER_DISCIPLINE.search(title or ""):
        return 0, "Reads as another discipline, not software"
    if _AMBIGUOUS.search(title or ""):
        return 14, "Engineering title, but the posting does not say software"
    return 7, "Role type unclear from the title"


def _level_points(job: dict[str, Any], screening: dict[str, Any], stated_yoe: Optional[float]) -> tuple[int, str]:
    title = job.get("title") or ""
    yoe = job.get("min_yoe") if job.get("min_yoe") is not None else stated_yoe
    if _SENIOR_TITLE.search(title):
        return 0, "Title is a senior, staff or lead role"
    if yoe is not None and yoe > 1:
        return 0, f"Asks for {yoe:g} years of experience"
    if _NEW_GRAD_TITLE.search(title):
        return 30, "Titled for new grads, interns or level I"
    if screening.get("new_grad_fit"):
        return 27, "Screening judged it a new-grad fit"
    if yoe is not None and yoe <= 1:
        return 22, f"States {yoe:g} years minimum"
    return 12, "No experience requirement stated"


# Requirements that only the posting body states. A new graduate on OPT cannot meet
# a doctorate requirement, and an internship that requires returning to school
# afterwards does not fit a final-term candidate -- neither is visible in any
# metadata field, which is why "does it meet the basic requirements" was only half
# answered by the search rules.
_PHD_REQUIRED = re.compile(r"(ph\.?\s?d\.?|doctorate|doctoral degree)[^.\n]{0,60}(is\s+)?(required|mandatory)|"
                           r"(requires?|must (have|hold)|minimum of)[^.\n]{0,40}(ph\.?\s?d\.?|doctorate)", re.I)
_ENROLMENT_REQUIRED = re.compile(
    r"(currently|actively)\s+enrolled[^.\n]{0,80}(and|,)?[^.\n]{0,40}(return|returning|remain)|"
    r"must\s+be\s+(currently\s+)?enrolled[^.\n]{0,60}(throughout|during|after|following)|"
    r"(return|returning)\s+to\s+(school|university|your studies|a degree)[^.\n]{0,60}(after|following|upon)|"
    r"must\s+be\s+returning\s+to\s+(school|university|classes)", re.I)


def _requirement_points(description: str, screening: dict[str, Any]) -> tuple[int, str]:
    if screening.get("intern_return_requirement") == "required":
        return 0, "Internship requires returning to school afterwards"
    if not (description or "").strip():
        return 12, "Posting not read yet, so its stated requirements are unknown"
    if _PHD_REQUIRED.search(description):
        return 0, "The posting requires a doctorate"
    if _ENROLMENT_REQUIRED.search(description):
        return 0, "Requires staying enrolled after the internship"
    return 25, "Nothing in the posting rules out a final-term new graduate"


def _visa_points(job: dict[str, Any], screening: dict[str, Any],
                 company_verdict: Optional[str]) -> tuple[int, str]:
    if screening.get("status") == "ok":
        verdict = screening.get("verdict")
        if screening.get("requires_citizenship"):
            return 0, "Requires citizenship or a clearance"
        if verdict == "likely":
            return 45, "Screening: sponsorship likely"
        if verdict == "unlikely":
            return 0, "Screening: sponsorship unlikely"
        return 20, "Screening could not settle sponsorship"
    if job.get("visa_sponsorship") is True:
        return 40, "The source marks it as sponsoring"
    if job.get("visa_sponsorship") is False:
        return 0, "The source marks it as not sponsoring"
    if company_verdict == "likely":
        return 36, "This employer has an H-1B filing history"
    if company_verdict == "unlikely":
        return 5, "This employer has no H-1B filing history"
    # Most postings say nothing at all. That is not evidence against sponsorship,
    # so it sits in the middle: unknown is what the AI review resolves.
    return 20, "Sponsorship unknown — nobody has checked this employer yet"


# Calibrated on this install's first 547 stored postings. Two facts decided the
# formula: a resume's vocabulary is ~1,000 terms and a posting uses 22-51 of them
# (p10-p90), so dividing by the vocabulary size squeezed every job into 0-3 of the
# 12 points and ranked nothing; and the raw hit count correlates 0.60 with how long
# the posting is, so a wordy job ad would win on length alone. Dividing by the
# square root of the posting's size removes most of that, and the resulting density
# spread 0.94 (p10) - 1.70 (p90) maps onto the points below.
_DENSITY_FLOOR, _DENSITY_CEILING = 0.8, 2.0


# Named technologies, for "does the posting ask for things my resume has?". The
# vocabulary overlap below counts every shared word -- "built", "rows",
# "workflows" -- so a posting full of ordinary prose scores like one full of her
# stack. This list is only technologies, so the share of the posting's stack she
# has is a direct answer, and the ones she lacks can be named in the explanation.
_TECH: dict[str, str] = {
    "Python": r"\bpython\b", "Java": r"\bjava\b(?!\s*script)", "C++": r"\bc\+\+", "C#": r"\bc#",
    "JavaScript": r"\bjavascript\b", "TypeScript": r"\btypescript\b", "Go": r"\bgolang\b|\bgo\s*(?:lang|,\s*(?:python|java|rust))",
    "Rust": r"\brust\b", "Kotlin": r"\bkotlin\b", "Swift": r"\bswift\b", "Scala": r"\bscala\b",
    "Ruby": r"\bruby\b|\brails\b", "PHP": r"\bphp\b", "SQL": r"\bsql\b",
    "React": r"\breact(?:\.js|js)?\b(?!\s+native)", "Angular": r"\bangular\b", "Vue": r"\bvue(?:\.js)?\b",
    "Node.js": r"\bnode(?:\.js|js)?\b", "Django": r"\bdjango\b", "Flask": r"\bflask\b", "FastAPI": r"\bfastapi\b",
    "Spring": r"\bspring(?:\s*boot)?\b", ".NET": r"\.net\b", "AWS": r"\baws\b|amazon web services",
    "GCP": r"\bgcp\b|google cloud", "Azure": r"\bazure\b", "Kubernetes": r"\bkubernetes\b|\bk8s\b",
    "Docker": r"\bdocker\b", "Terraform": r"\bterraform\b", "Kafka": r"\bkafka\b", "Spark": r"\bspark\b",
    "PostgreSQL": r"\bpostgres(?:ql)?\b", "MySQL": r"\bmysql\b", "MongoDB": r"\bmongo(?:db)?\b",
    "Redis": r"\bredis\b", "GraphQL": r"\bgraphql\b", "PyTorch": r"\bpytorch\b", "TensorFlow": r"\btensorflow\b",
    "LLMs": r"\bllms?\b|large language model", "RAG": r"\brag\b|retrieval[- ]augmented",
    "LangChain": r"\blangchain\b", "Agents": r"\b(?:ai|llm)\s+agents?\b|\bagentic\b",
    "Linux": r"\blinux\b", "Embedded C": r"\bembedded\b", "RTOS": r"\brtos\b", "Verilog": r"\bverilog\b|\bvhdl\b",
    "MATLAB": r"\bmatlab\b", "Salesforce": r"\bsalesforce\b|\bapex\b", "SAP": r"\bsap\b",
    "Unreal": r"\bunreal\b", "OpenGL": r"\bopengl\b", "Pytest": r"\bpytest\b", "Git": r"\bgit\b",
    "FAISS": r"\bfaiss\b", "Supabase": r"\bsupabase\b", "XGBoost": r"\bxgboost\b",
}
_TECH_RX = {name: re.compile(rx, re.I) for name, rx in _TECH.items()}


def technologies(text: str) -> set[str]:
    return {name for name, rx in _TECH_RX.items() if rx.search(text or "")}


def _coverage_points(body: str, terms: set[str]) -> tuple[Optional[int], str]:
    """Share of the posting's named technologies that are on this resume, as points out of 60.

    None when the posting names fewer than three: too few to judge by.
    """
    asked = technologies(body)
    if len(asked) < 3:
        return None, ""
    have = technologies(" ".join(terms))
    covered = asked & have
    share = len(covered) / len(asked)
    points = max(0, min(60, round((share - 0.15) / 0.6 * 60)))
    missing = sorted(asked - have)
    why = f"has {len(covered)}/{len(asked)} of its named technologies"
    if missing:
        why += " — missing " + ", ".join(missing[:5]) + ("…" if len(missing) > 5 else "")
    return points, why


def _stack_points(text: str, job: dict[str, Any], terms: set[str]) -> tuple[int, str, float]:
    """Overlap between one resume and the posting, as points out of 60.

    Half from shared vocabulary, half from the share of the posting's named
    technologies the resume has, when the posting names enough to judge by.
    """
    if not terms:
        return 0, "No resume vocabulary available", 0.0
    body = text or ""
    haystack = _tokens(" ".join(filter(None, [job.get("title"), job.get("requirements_summary"),
                                              " ".join(job.get("technical_tools") or []), body])))
    hits = terms & haystack
    if not body:
        # Title and metadata only: a handful of words cannot carry 60 points.
        return min(18, len(hits) * 2), f"{len(hits)} resume terms in the title only (posting not read yet)", 0.0
    density = len(hits) / max(len(haystack), 1) ** 0.5
    share = (density - _DENSITY_FLOOR) / (_DENSITY_CEILING - _DENSITY_FLOOR)
    points = max(0, min(60, round(share * 60)))
    why = f"{len(hits)} resume terms in the posting ({density:.2f} per √word)"
    coverage, coverage_why = _coverage_points(body, terms)
    if coverage is not None:
        points = round((points + coverage) / 2)
        why += f"; {coverage_why}"
    return points, why, density


def _fresh_points(job: dict[str, Any]) -> tuple[int, str]:
    millis = job.get("published_millis")
    if not millis:
        return 3, "No publication date"
    days = (time.time() * 1000 - float(millis)) / 86_400_000
    if days <= 2:
        return 8, "Posted in the last two days"
    if days <= 7:
        return 6, "Posted this week"
    if days <= 14:
        return 4, "Posted in the last two weeks"
    if days <= 30:
        return 2, "Posted this month"
    return 0, f"Posted {days:.0f} days ago"


# Where she wants to live, as a bonus on the combined ranking. Not part of either
# score: a job in Austin is no less gettable and no less her kind of work, she
# would just rather be in Seattle or California. Override in setup/search.json:
#   "ranking": {"location_bonus": [{"label": "...", "pattern": "regex", "points": 12}]}
_DEFAULT_LOCATION_BONUS = [
    {"label": "Seattle area", "points": 12,
     "pattern": r"\b(seattle|bellevue|redmond|kirkland|bothell|issaquah|renton|tacoma|everett|woodinville)\b|,\s*wa\b"},
    {"label": "California", "points": 12,
     "pattern": r"\bcalifornia\b|,\s*ca\b|\bbay area\b|\b(san francisco|palo alto|mountain view|sunnyvale|"
                r"san jose|santa clara|menlo park|cupertino|redwood city|san mateo|south san francisco|"
                r"foster city|burlingame|oakland|berkeley|emeryville|fremont|milpitas|pleasanton|"
                r"los angeles|santa monica|culver city|el segundo|hawthorne|torrance|long beach|pasadena|"
                r"irvine|costa mesa|san diego|carlsbad|la jolla|sacramento|santa barbara)\b"},
]


def _location_rules() -> list[tuple[str, int, re.Pattern]]:
    global _LOCATION_CACHE
    try:
        mtime = (ROOT / "setup" / "search.json").stat().st_mtime
    except OSError:
        mtime = 0
    if _LOCATION_CACHE and _LOCATION_CACHE[0] == mtime:
        return _LOCATION_CACHE[1]
    rules = _DEFAULT_LOCATION_BONUS
    try:
        cfg = json.loads((ROOT / "setup" / "search.json").read_text())
        rules = (cfg.get("ranking") or {}).get("location_bonus", rules)
    except (OSError, ValueError):
        pass
    compiled = [(r["label"], int(r.get("points", 0)), re.compile(r["pattern"], re.I)) for r in rules]
    _LOCATION_CACHE = (mtime, compiled)
    return compiled


_LOCATION_CACHE: Optional[tuple[float, list]] = None


def _location_points(job: dict[str, Any]) -> tuple[int, str]:
    location = job.get("location") or ""
    best = (0, "")
    for label, points, rx in _location_rules():
        if rx.search(location) and points > best[0]:
            best = (points, label)
    if best[0]:
        return best[0], f"In a preferred location ({best[1]})"
    return 0, "Not in a preferred location" if location else "No location stated"


def eligibility(row: dict[str, Any], description: str = "",
                company_verdict: Optional[str] = None) -> dict[str, Any]:
    """Can she actually get this job? 100 points: visa 45, level 30, requirements 25.

    It reads as confidence, not as a verdict. A posting that states a bar is already
    gone -- the search rules drop it, and the free pre-screen marks it Not suitable --
    so what is left here is mostly silence, and silence scores in the middle. The AI
    review is what turns an unknown into a likely or an unlikely.
    """
    job = row.get("job") or {}
    screening = row.get("screening") or {}
    stated_yoe, _ = infer_min_yoe(description) if description else (None, False)
    parts = {}
    for name, (points, why) in (
        ("visa", _visa_points(job, screening, company_verdict)),
        ("level", _level_points(job, screening, stated_yoe)),
        ("requirements", _requirement_points(description, screening)),
    ):
        parts[name] = {"points": points, "why": why}
    return {"score": sum(p["points"] for p in parts.values()), "parts": parts}


def match(row: dict[str, Any], description: str = "",
          vocabularies: Optional[dict[str, list[str]]] = None) -> dict[str, Any]:
    """How well it fits HER, and which resume to send. 100 points: role 40, stack 60.

    Scored once per resume version; the best one wins and is reported, so the number
    and the "send the MLE one" advice come from the same comparison.
    """
    job = row.get("job") or {}
    if vocabularies is None:
        vocabularies = resume_vocabularies()
    role_points, role_why = _role_points(job.get("title") or "")
    best: tuple[int, str, str, float] = (0, "no resume read", "", 0.0)
    per_version: dict[str, int] = {}
    for version, terms in sorted(vocabularies.items()):
        points, why, density = _stack_points(description, job, set(terms))
        per_version[version] = points
        if points > best[0] or not best[2]:
            best = (points, why, version, density)
    stack_points, stack_why, version, _ = best
    runner_up = sorted(per_version.items(), key=lambda kv: -kv[1])[1:2]
    if not per_version:
        reason = "No resume to compare against"
    elif not (description or "").strip() or (runner_up and runner_up[0][1] == stack_points):
        # Nothing to compare: with no posting body every resume ties, and picking the
        # alphabetically first one would quietly label half the list MLE. Fall back to
        # the title rule, which is what this app did before and is honest about it.
        from jobFilter.profile import job_resume
        version, why = job_resume(job)
        unread = not (description or "").strip()
        reason = (f"{version.upper()} resume, {why} — "
                  + ("the posting has not been read, so there is nothing better to go on"
                     if unread else "the posting matches both resumes equally"))
    else:
        reason = (f"Matches your {version.upper()} resume best"
                  + (f" ({stack_points} vs {runner_up[0][1]} for {runner_up[0][0].upper()})" if runner_up else ""))
    return {"score": role_points + stack_points, "resume": version if per_version else None,
            "resume_why": reason, "per_resume": per_version,
            "parts": {"role": {"points": role_points, "why": role_why},
                      "stack": {"points": stack_points, "why": stack_why}}}


def explain(row: dict[str, Any], vocabularies: Optional[dict[str, list[str]]] = None,
            description: str = "", company_verdict: Optional[str] = None,
            terms: Optional[set[str]] = None) -> dict[str, Any]:
    """Both axes plus a combined number for the default ordering.

    The two are reported separately because they mean different things: "85 eligible
    / 40 match" is a job she can get but would not enjoy, "40 / 85" is the opposite,
    and one blended number hides which is which. The blend is only the default sort,
    with freshness as a small tiebreaker.
    """
    if vocabularies is None and terms is not None:      # older callers passed a pooled set
        vocabularies = {"resume": sorted(terms)}
    elig = eligibility(row, description, company_verdict)
    fit = match(row, description, vocabularies)
    fresh_points, fresh_why = _fresh_points(row.get("job") or {})
    location_points, location_why = _location_points(row.get("job") or {})
    total = round(0.47 * elig["score"] + 0.47 * fit["score"] + 0.75 * fresh_points + location_points)
    # A posting already ruled out should never sit at the top of the list, but its
    # scores stay visible so the reason is readable rather than mysterious.
    state = (row.get("review") or {}).get("state")
    if state == "not_suitable" or row.get("app_status"):
        total = min(total, 20)
    parts = {**{f"eligible.{k}": v for k, v in elig["parts"].items()},
             **{f"match.{k}": v for k, v in fit["parts"].items()},
             "fresh": {"points": fresh_points, "why": fresh_why},
             "location": {"points": location_points, "why": location_why}}
    return {"score": total, "eligible": elig["score"], "match": fit["score"],
            "resume": fit["resume"], "resume_why": fit["resume_why"], "per_resume": fit["per_resume"],
            "eligible_parts": elig["parts"], "match_parts": fit["parts"],
            "fresh": {"points": fresh_points, "why": fresh_why},
            "location": {"points": location_points, "why": location_why}, "parts": parts,
            "reasons": [p["why"] for p in parts.values() if p["points"] > 0] or [fit["parts"]["role"]["why"]]}


def score(row: dict[str, Any], **kw) -> int:
    return explain(row, **kw)["score"]


# ----- posting bodies ---------------------------------------------------------------
def pack(text: str) -> bytes:
    """Compress a posting body for storage: ~7 KB of JD text becomes ~2.5 KB."""
    return zlib.compress((text or "")[:20000].encode("utf-8", "replace"), 6)


def unpack(blob: Any) -> str:
    if not blob:
        return ""
    try:
        return zlib.decompress(blob).decode("utf-8", "replace")
    except Exception:
        return ""

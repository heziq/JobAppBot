"""Deterministic suitability states, with durable user overrides above AI evidence."""
from __future__ import annotations

STATES = ("suitable", "not_suitable", "needs_review")

# `filter_reason` marks a row the search rules rejected, but it is also used to
# keep a row out of the jobs list for other reasons. These are not rejections:
# an unknown field the rules could not evaluate, an ingestion duplicate, or a
# row that exists only as application history.
IMPORTED_HISTORY_REASON = "imported application history"
NOT_A_REJECTION = ("?", "not stated", "'None'", "duplicate", IMPORTED_HISTORY_REASON)
TAG_VALUES = {
    "new_grad": ("yes", "no", "unknown"),
    "sponsorship": ("supported", "not_supported", "likely", "unlikely", "unknown"),
    "citizenship": ("yes", "no", "unknown"),
}


def validate_changes(changes: dict) -> None:
    if not isinstance(changes, dict) or set(changes) - {"conclusion", "tags", "custom_tags", "pending"}:
        raise ValueError("Invalid review fields")
    if "pending" in changes and not isinstance(changes["pending"], bool):
        raise ValueError("Pending must be true or false")
    if "conclusion" in changes and changes["conclusion"] not in (*STATES, None):
        raise ValueError("Invalid suitability conclusion")
    if "tags" in changes:
        tags = changes["tags"]
        if not isinstance(tags, dict) or set(tags) - TAG_VALUES.keys():
            raise ValueError("Invalid tag names")
        for name, value in tags.items():
            if value not in TAG_VALUES[name]:
                raise ValueError(f"Invalid {name} tag")
    if "custom_tags" in changes:
        tags = changes["custom_tags"]
        if not isinstance(tags, list) or len(tags) > 20 or any(
            not isinstance(t, str) or not t.strip() or len(t) > 50 for t in tags
        ):
            raise ValueError("Use up to 20 tags, each 1–50 characters")


def _sponsorship(job: dict, screen: dict, ok: bool) -> str:
    """Two kinds of evidence, which answer two different questions.

    The source's own flag is about THIS posting: hiring.cafe carries "Offers
    Sponsorship" / "Does Not Offer Sponsorship" / "U.S. Citizenship is
    Required" extracted from the listing. A screening *verdict* is about the
    EMPLOYER -- "State Street files hundreds of H-1B petitions a year" says
    nothing about whether this particular req is open to one, and the model
    never sees the source's field, so it reports `not_mentioned` and then
    answers from filing history.

    So a screening overrides the flag only where it read a statement in the
    posting itself. Otherwise a posting the source marks as not sponsoring
    stays a blocker, which is the safer direction: one lost opportunity among
    a thousand listings, against an application that cannot be accepted.
    """
    stated = screen.get("statement") if ok else None
    if stated == "no_sponsorship":
        return "not_supported"
    if stated == "sponsors":
        return "supported"
    if job.get("visa_sponsorship") is False:
        return "not_supported"
    if ok:
        return screen.get("verdict") or "unknown"
    return "likely" if job.get("visa_sponsorship") is True else "unknown"


def assess(row: dict) -> dict:
    """Recompute on every read: manual conclusion > edited tags > source evidence.

    Any blocker -> not_suitable. All required positive signals -> suitable.
    Incomplete/conflicting evidence -> needs_review. Clearing an override returns
    to the current automatic state, not a stale saved AI conclusion.
    """
    job, screen = row["job"], row.get("screening") or {}
    ok = screen.get("status") == "ok"
    yoe = job.get("min_yoe")
    ng = screen.get("new_grad_fit") if ok else None
    if yoe is not None and yoe > 1:
        ng = False  # A stated experience minimum beats an optimistic AI label.
    citizenship = screen.get("requires_citizenship") if ok else None
    auto_tags = {
        "new_grad": ("yes" if ng else "no") if ng is not None else
                    ("yes" if yoe <= 1 else "no") if yoe is not None else "unknown",
        "sponsorship": _sponsorship(job, screen, ok),
        "citizenship": ("yes" if citizenship else "no") if citizenship is not None else
                       "yes" if job.get("security_clearance") not in (None, "", "None") else "unknown",
    }
    saved = row.get("review_overrides") or {}
    tags = {**auto_tags, **saved.get("tags", {})}
    blockers = []
    reason = row.get("filter_reason") or ""
    if reason and not any(unknown in reason for unknown in NOT_A_REJECTION):
        blockers.append("Search rule: " + reason)
    if tags["new_grad"] == "no":
        blockers.append("Not a new-grad role")
    if tags["sponsorship"] == "not_supported":
        blockers.append("Sponsorship explicitly not supported")
    if tags["citizenship"] == "yes":
        blockers.append("Citizenship or security clearance required")
    # An internship that requires returning to school afterwards does not fit a
    # final-term candidate. Only an explicit statement in the posting counts;
    # silence means the requirement does not apply.
    if ok and screen.get("intern_return_requirement") == "required":
        blockers.append("Internship requires returning to school afterwards")
    if blockers:
        automatic, reasons = "not_suitable", blockers
    elif tags["new_grad"] == "yes" and tags["sponsorship"] in ("supported", "likely") and tags["citizenship"] == "no":
        automatic, reasons = "suitable", ["New-grad fit, likely sponsorship, and no citizenship/clearance restriction indicated"]
    else:
        automatic, reasons = "needs_review", ["Suitability is uncertain; no clear blocker found"]
    override = saved.get("conclusion")
    return {"state": override or automatic, "override": override,
            "automatic_state": automatic, "reasons": reasons,
            "auto_tags": auto_tags, "tags": tags, "tag_overrides": saved.get("tags", {}),
            "custom_tags": saved.get("custom_tags", []), "pending": saved.get("pending", False)}

"""Excel output for a list of stored job rows."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font
from openpyxl.utils import get_column_letter

COLUMNS: list[tuple[str, str, int]] = [
    # header, key into flattened row, column width
    ("First seen", "first_seen", 20),
    ("Posted", "published_at", 20),
    ("Title", "title", 45),
    ("Company", "company", 28),
    ("Location", "location", 32),
    ("Workplace", "workplace_type", 11),
    ("Min YoE", "min_yoe", 9),
    ("Visa flag", "visa", 10),
    ("Clearance", "security_clearance", 14),
    ("Salary min", "yearly_min_comp", 12),
    ("Salary max", "yearly_max_comp", 12),
    ("Category", "category", 22),
    ("Rule exclusion", "filter_reason", 50),
    ("Tools", "tools", 40),
    ("Requirements", "requirements_summary", 80),
    ("Apply URL", "apply_url", 60),
    ("hiring.cafe URL", "hc_url", 60),
    ("Sponsor?", "sponsor", 11),
    ("Fit", "fit", 6),
    ("Screening", "screen_summary", 70),
    ("ATS", "source", 12),
    ("Via", "via", 12),
]


def flatten(row: dict[str, Any]) -> dict[str, Any]:
    job = row["job"]
    return {
        "first_seen": (row.get("first_seen") or "")[:16].replace("T", " "),
        "published_at": (job.get("published_at") or "")[:16].replace("T", " "),
        "title": job.get("title"),
        "company": job.get("company"),
        "filter_reason": row.get("filter_reason") or "",
        "location": job.get("location"),
        "workplace_type": job.get("workplace_type"),
        "min_yoe": job.get("min_yoe"),
        "visa": "yes" if job.get("visa_sponsorship") else "",
        "security_clearance": job.get("security_clearance"),
        "yearly_min_comp": job.get("yearly_min_comp"),
        "yearly_max_comp": job.get("yearly_max_comp"),
        "category": job.get("category"),
        "tools": ", ".join(job.get("technical_tools") or []),
        "requirements_summary": job.get("requirements_summary"),
        "apply_url": job.get("apply_url"),
        "hc_url": row.get("hc_url") or job.get("hc_url"),
        "source": job.get("source"),
        "via": job.get("via") or row.get("via") or "hiringcafe",
        "sponsor": (row.get("screening") or {}).get("verdict") or "",
        "fit": (row.get("screening") or {}).get("fit_score"),
        "screen_summary": (row.get("screening") or {}).get("summary") or "",
    }


VIA_LABEL = {"hiringcafe": "hiring.cafe", "simplify": "Simplify", "startupjobs": "startup.jobs", "applyguy": "ApplyGuy", "speedyapply": "SpeedyApply"}


def _fill_sheet(ws, rows: list[dict[str, Any]]) -> None:
    ws.append([h for h, _, _ in COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for r in rows:
        flat = flatten(r)
        ws.append([flat.get(k) for _, k, _ in COLUMNS])
    for i, (_, key, width) in enumerate(COLUMNS, 1):
        ws.column_dimensions[get_column_letter(i)].width = width
        if key in ("apply_url", "hc_url"):
            for cell in ws[get_column_letter(i)][1:]:
                if cell.value:
                    cell.hyperlink = cell.value
                    cell.font = Font(color="0563C1", underline="single")
    for row_cells in ws.iter_rows(min_row=2):
        for cell in row_cells:
            cell.alignment = Alignment(vertical="top", wrap_text=False)
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions


def _stable_group(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Within equal (found day, posted day) buckets, order by company, title, location."""
    out: list[dict[str, Any]] = []
    bucket: list[dict[str, Any]] = []
    key = lambda r: ((r.get("first_seen_date") or (r.get("first_seen") or "")[:10]), (r["job"].get("published_at") or "")[:10])
    for r in rows:
        if bucket and key(bucket[-1]) != key(r):
            out += sorted(bucket, key=lambda x: ((x["job"].get("company") or "").lower(), x["job"].get("title") or "", x["job"].get("location") or ""))
            bucket = []
        bucket.append(r)
    out += sorted(bucket, key=lambda x: ((x["job"].get("company") or "").lower(), x["job"].get("title") or "", x["job"].get("location") or ""))
    return out


def write_excel(rows: list[dict[str, Any]], path: str | Path, sheet_title: str = "jobs") -> Path:
    """One workbook: sheet 'all' (newest discovery first) plus one sheet per source."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    # same order as the web page: day found desc, posting day desc, then company / title / location
    rows = sorted(rows, key=lambda r: (r.get("first_seen_date") or (r.get("first_seen") or "")[:10], (r["job"].get("published_at") or "")[:10]), reverse=True)
    rows = _stable_group(rows)
    wb = Workbook()
    ws = wb.active
    ws.title = "all"
    _fill_sheet(ws, rows)
    by_via: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_via.setdefault(r["job"].get("via") or r.get("via") or "hiringcafe", []).append(r)
    for via in sorted(by_via, key=lambda v: list(VIA_LABEL).index(v) if v in VIA_LABEL else 99):
        _fill_sheet(wb.create_sheet(VIA_LABEL.get(via, via)[:31]), by_via[via])
    wb.save(path)
    return path


# ----- application ledger -----------------------------------------------------------
# A separate export from the jobs one above, because it answers a different question.
# The jobs sheet is a worklist: what is open, what to read next. This one is the
# record of what has actually been sent -- the thing worth keeping outside the app,
# since the postings expire and the database is one file on one laptop.
APPLICATION_COLUMNS: list[tuple[str, str, int]] = [
    ("Submitted", "submitted", 20),
    ("Status", "status", 14),
    ("Company", "company", 28),
    ("Title", "title", 45),
    ("Location", "location", 32),
    ("Workplace", "workplace_type", 11),
    ("Applied by", "engine", 14),
    ("Note", "note", 50),
    ("Timeline", "timeline", 60),
    ("Last update", "updated_at", 20),
    ("Attempts", "attempts", 9),
    ("Open questions", "open_questions", 14),
    ("Summary", "summary", 70),
    ("Apply URL", "apply_url", 60),
    ("Source", "via", 14),
    ("Job id", "job_id", 36),
]

# `manual` covers both an application filled in by hand in the browser and one
# imported from the old dashboard ledger; the engine names are internal.
ENGINE_LABEL = {"manual": "manual", "claude-chrome": "Claude (Chrome)", "codex": "Codex"}

STATUS_LABEL = {"oa": "online assessment", "interview": "interview", "offer": "offer",
                "skipped": "not submitted", "already_applied": "already applied",
                "review_ready": "ready to submit", "needs_answer": "needs your answer"}


def timeline(events: list[dict[str, Any]]) -> str:
    """"submitted 2026-11-20 > interview 2026-12-01 > rejected 2026-12-02".

    One cell rather than one row per event, because the ledger is read one line per
    application; the full event rows are their own sheet.
    """
    parts = []
    for e in events or []:
        label = STATUS_LABEL.get(e.get("to_status") or "", e.get("to_status") or "")
        day = (e.get("at") or "")[:10]
        parts.append(f"{label} {day}".strip() + (" ?" if e.get("source") == "backfill" else ""))
    return " > ".join(parts)


def flatten_application(app: dict[str, Any]) -> dict[str, Any]:
    job = app.get("job") or {}
    submitted = (app.get("submitted_at") or "")[:16].replace("T", " ")
    # An estimated date is the migration's guess (`updated_at` of a row that predates
    # the submitted_at column), not something to read as the day it was sent.
    if submitted and app.get("submitted_at_estimated"):
        submitted += " (approx.)"
    return {
        "submitted": submitted,
        "status": app.get("status"),
        "company": job.get("company"),
        "title": job.get("title"),
        "location": job.get("location"),
        "workplace_type": job.get("workplace_type"),
        "engine": ENGINE_LABEL.get(app.get("engine") or "", app.get("engine")),
        "note": app.get("note") or "",
        "timeline": timeline(app.get("events") or []),
        "updated_at": (app.get("updated_at") or "")[:16].replace("T", " "),
        "attempts": app.get("attempts"),
        "open_questions": app.get("open_questions") or 0,
        "summary": app.get("summary") or "",
        "apply_url": job.get("apply_url") or app.get("page_url") or "",
        "via": VIA_LABEL.get(job.get("via") or "", job.get("via") or ""),
        "job_id": app.get("job_id"),
    }


def _fill_application_sheet(ws, apps: list[dict[str, Any]]) -> None:
    ws.append([h for h, _, _ in APPLICATION_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    for app in apps:
        flat = flatten_application(app)
        ws.append([flat.get(k) for _, k, _ in APPLICATION_COLUMNS])
    for i, (_, key, width) in enumerate(APPLICATION_COLUMNS, 1):
        ws.column_dimensions[get_column_letter(i)].width = width
        if key == "apply_url":
            for cell in ws[get_column_letter(i)][1:]:
                if cell.value:
                    cell.hyperlink = cell.value
                    cell.font = Font(color="0563C1", underline="single")
    for row_cells in ws.iter_rows(min_row=2):
        for cell in row_cells:
            cell.alignment = Alignment(vertical="top", wrap_text=False)
    ws.freeze_panes = "A2"
    if apps:
        ws.auto_filter.ref = ws.dimensions


def applications_workbook(apps: list[dict[str, Any]]):
    """Workbook: sheet 'all' plus one per status, so 'what did I send' is one click.

    Status sheets rather than source sheets: for the ledger the interesting split is
    submitted / interviewing / rejected, not which board the posting came from.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "all"
    _fill_application_sheet(ws, apps)
    _fill_event_sheet(wb.create_sheet("timeline"), apps)
    by_status: dict[str, list[dict[str, Any]]] = {}
    for app in apps:
        by_status.setdefault(app.get("status") or "unknown", []).append(app)
    for status in sorted(by_status):
        _fill_application_sheet(wb.create_sheet(status[:31]), by_status[status])
    return wb


EVENT_COLUMNS: list[tuple[str, int]] = [("When", 20), ("Company", 28), ("Title", 45),
                                        ("From", 18), ("To", 18), ("Note", 50), ("Recorded by", 14)]


def _fill_event_sheet(ws, apps: list[dict[str, Any]]) -> None:
    """Every status change, newest first: the answer to "how long did that take".

    A reconstructed row (`source: backfill`) says so in the last column, because it
    was derived from two timestamps on an application that predates the event log
    rather than observed when it happened.
    """
    ws.append([h for h, _ in EVENT_COLUMNS])
    for cell in ws[1]:
        cell.font = Font(bold=True)
    rows = []
    for app in apps:
        job = app.get("job") or {}
        for e in app.get("events") or []:
            rows.append([(e.get("at") or "")[:16].replace("T", " "), job.get("company"), job.get("title"),
                         STATUS_LABEL.get(e.get("from_status") or "", e.get("from_status") or ""),
                         STATUS_LABEL.get(e.get("to_status") or "", e.get("to_status") or ""),
                         e.get("note") or "", e.get("source")])
    for row in sorted(rows, key=lambda r: r[0], reverse=True):
        ws.append(row)
    for i, (_, width) in enumerate(EVENT_COLUMNS, 1):
        ws.column_dimensions[get_column_letter(i)].width = width
    ws.freeze_panes = "A2"
    if rows:
        ws.auto_filter.ref = ws.dimensions


def write_applications_excel(apps: list[dict[str, Any]], path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    applications_workbook(apps).save(path)
    return path


def applications_csv(apps: list[dict[str, Any]]) -> str:
    """The same rows as one flat CSV, for Sheets, Notion or a diff against last month."""
    import csv
    import io
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([h for h, _, _ in APPLICATION_COLUMNS])
    for app in apps:
        flat = flatten_application(app)
        writer.writerow(["" if flat.get(k) is None else flat.get(k) for _, k, _ in APPLICATION_COLUMNS])
    return buf.getvalue()

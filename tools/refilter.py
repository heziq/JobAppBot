"""Re-apply the current rules to postings already in the database.

    python tools/refilter.py --dry-run
    python tools/refilter.py

A rule change only affects future scans: a posting already stored keeps the
`filter_reason` it was given. That is usually fine, but when a rule was *wrong* the
postings it wrongly rejected are sitting in the database and a rescan will not
recover them — an employer board only lists a posting while it is open, and the
7-day window has moved on.

This re-evaluates stored postings against the rules in setup/search.json now, and
rewrites `filter_reason`. Countries are recomputed from the stored location string,
since that is what the country rule reads.

Rows rejected for a reason that depends on something not stored are left alone:
the experience rules read the posting body, which is only kept for postings that
have been pre-screened, so re-judging them here would turn "requires 5 yoe" into a
false keep. Pass --all to re-judge those too.

The database is backed up first, to `jobs.db.bak-before-refilter-<timestamp>`.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from jobFilter.cli import load_config                      # noqa: E402
from jobFilter.filters import RULES, worth_storing          # noqa: E402
from jobFilter.models import Job                            # noqa: E402
from jobFilter.sources import guess_countries               # noqa: E402

# Reasons whose inputs are not stored on the row; re-judging them would invent a keep.
EXPERIENCE_REASONS = ("requires ", "experience not stated")


def _rebuild(row) -> Job:
    """The stored Job, with the two fields that live in columns rather than in job_json.

    `published_at` / `published_millis` are columns; rebuilding from job_json alone
    left them None, which silently disabled the age rule and "recovered" postings
    from months ago.
    """
    data = json.loads(row["job_json"])
    job = Job(**{k: v for k, v in data.items() if k in Job.__dataclass_fields__})
    job.published_at = job.published_at or row["published_at"]
    job.published_millis = job.published_millis or row["published_millis"]
    job.countries = guess_countries(job.location or "",
                                    assume_us_for_remote=job.via in ("simplify", "greenhouse", "ashby"))
    return job


def reason_for(job: Job, rules: dict) -> str | None:
    return next((r for rule in RULES if (r := rule(job, rules))), None)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", type=Path, default=ROOT / "data" / "jobs.db")
    ap.add_argument("--config", type=Path, default=ROOT / "setup" / "search.json")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--all", action="store_true", help="also re-judge experience-based rejections")
    args = ap.parse_args()

    rules = load_config(args.config)["rules"]
    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT id, filter_reason, job_json, published_at, published_millis FROM jobs").fetchall()

    changes: list[tuple[str | None, str]] = []
    before, after = Counter(), Counter()
    recovered, newly_rejected, dropped = [], [], []
    for row in rows:
        old = row["filter_reason"] or None
        if old and not args.all and any(old.startswith(p) for p in EXPERIENCE_REASONS):
            continue
        if old == "imported application history" or json.loads(row["job_json"]).get("via") == "history":
            continue                      # a record of an application, not a search result
        job = _rebuild(row)
        new = reason_for(job, rules)
        data = json.loads(row["job_json"])
        before[old or "(kept)"] += 1
        after[new or "(kept)"] += 1
        if new != old or job.countries != data.get("countries"):
            data["countries"] = job.countries
            changes.append((new, row["id"]))
            if old and not new:
                recovered.append((data.get("company"), data.get("title"), data.get("location"), old))
            elif new and not old:
                newly_rejected.append((data.get("company"), data.get("title"), new))
            elif new and not worth_storing(new):
                dropped.append(row["id"])
            conn.execute("UPDATE jobs SET job_json = ? WHERE id = ?", (json.dumps(data), row["id"]))

    print(f"{len(rows)} rows, {len(changes)} would change")
    print(f"  recovered (now kept): {len(recovered)}")
    print(f"  newly rejected:       {len(newly_rejected)}")
    for company, title, location, old in recovered[:10]:
        print(f"    + {str(company)[:22]:22} {str(title)[:42]:42} {str(location)[:28]:28} was: {old}")
    for company, title, new in newly_rejected[:10]:
        print(f"    - {str(company)[:22]:22} {str(title)[:42]:42} now: {new}")

    if args.dry_run:
        conn.rollback()
        print("\ndry run: nothing written")
        return 0
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = args.db.with_name(args.db.name + f".bak-before-refilter-{stamp}")
    conn.rollback()
    conn.close()
    # sqlite's own backup, not a file copy: in WAL mode recent writes can still be
    # in jobs.db-wal, which copying jobs.db alone would leave out.
    src, dst = sqlite3.connect(args.db), sqlite3.connect(backup)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    print(f"\nbacked up to {backup.name}")

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    for row in rows:
        old = row["filter_reason"] or None
        if old and not args.all and any(old.startswith(p) for p in EXPERIENCE_REASONS):
            continue
        if old == "imported application history":
            continue
        job = _rebuild(row)
        new = reason_for(job, rules)
        data = json.loads(row["job_json"])
        data["countries"] = job.countries
        conn.execute("UPDATE jobs SET job_json = ?, filter_reason = ? WHERE id = ?",
                     (json.dumps(data), new, row["id"]))
    conn.commit()
    kept = conn.execute("SELECT COUNT(*) FROM jobs WHERE filter_reason IS NULL").fetchone()[0]
    print(f"written. {kept} postings now pass the rules.")
    conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

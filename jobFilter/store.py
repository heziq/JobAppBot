"""SQLite collection of fetched jobs and their rule exclusions, deduped across runs."""
from __future__ import annotations

import json
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from jobFilter.models import Job
from jobFilter.suitability import assess, validate_changes
from jobFilter.providers import APPLICATION_ENGINES, CLAUDE, CODEX, LEGACY_CODEX, validate_engine

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            TEXT PRIMARY KEY,
    dedup_key     TEXT,
    first_seen    TEXT NOT NULL,        -- UTC ISO
    first_seen_date TEXT NOT NULL,      -- local YYYY-MM-DD, used for daily views/excel
    last_seen     TEXT NOT NULL,
    seen_count    INTEGER NOT NULL DEFAULT 1,
    first_run_id  TEXT NOT NULL,
    published_at  TEXT,
    published_millis INTEGER,
    title         TEXT,
    company       TEXT,
    location      TEXT,
    apply_url     TEXT,
    hc_url        TEXT,
    visa_hint     INTEGER,
    via           TEXT NOT NULL DEFAULT 'hiringcafe',
    norm_url      TEXT,
    norm_key      TEXT,
    job_json      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_dedup ON jobs(dedup_key);
CREATE INDEX IF NOT EXISTS jobs_first_seen ON jobs(first_seen);
CREATE INDEX IF NOT EXISTS jobs_first_seen_date ON jobs(first_seen_date);
CREATE TABLE IF NOT EXISTS applications (
    job_id        TEXT PRIMARY KEY REFERENCES jobs(id),
    status        TEXT NOT NULL DEFAULT 'queued',
    engine        TEXT NOT NULL DEFAULT 'claude-chrome',
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    attempts      INTEGER NOT NULL DEFAULT 0,
    session_id    TEXT,
    summary       TEXT,
    page_url      TEXT,
    screenshot    TEXT,
    log_path      TEXT,
    note          TEXT,
    result_json   TEXT,
    settings_json TEXT,
    submitted_at TEXT,
    submitted_at_estimated INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS applications_status ON applications(status);
CREATE TABLE IF NOT EXISTS application_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL REFERENCES jobs(id),
    from_status TEXT,                     -- NULL for the first event of an application
    to_status   TEXT NOT NULL,
    note        TEXT,
    source      TEXT NOT NULL DEFAULT 'you',   -- you | engine | import | backfill
    at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS application_events_job ON application_events(job_id, at);
CREATE TABLE IF NOT EXISTS questions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    question    TEXT NOT NULL,
    options     TEXT,
    answer      TEXT,
    status      TEXT NOT NULL DEFAULT 'open',
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS questions_status ON questions(status);
CREATE TABLE IF NOT EXISTS screenings (
    job_id        TEXT PRIMARY KEY REFERENCES jobs(id),
    status        TEXT NOT NULL,            -- ok | failed
    verdict       TEXT,                     -- likely | unlikely | unknown  (will this employer sponsor?)
    statement     TEXT,                     -- what the posting itself says: sponsors | no_sponsorship | not_mentioned
    requires_citizenship INTEGER,
    new_grad_fit  INTEGER,
    intern_return_requirement TEXT,   -- not_an_internship | required | not_required | not_mentioned
    fit_score     INTEGER,
    summary       TEXT,
    evidence_json TEXT,
    sources_json  TEXT,
    model         TEXT,
    cost_usd      REAL,
    screened_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS company_sponsorship (
    company_key   TEXT PRIMARY KEY,         -- normalized company name
    company       TEXT,
    verdict       TEXT,                     -- likely | unlikely | unknown
    evidence_json TEXT,
    sources_json  TEXT,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS descriptions (
    job_id      TEXT PRIMARY KEY REFERENCES jobs(id),
    body        BLOB,                     -- zlib-compressed plain text, see scoring.pack
    chars       INTEGER,
    fetched_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS runs (
    run_id      TEXT PRIMARY KEY,
    started_at  TEXT NOT NULL,
    fetched     INTEGER,
    kept        INTEGER,
    new_jobs    INTEGER,
    search_state_json TEXT
);
"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso() -> str:
    return utc_now().isoformat(timespec="seconds")


NORM_KEY_VERSION = 5  # Greenhouse variants; preserve full Workday year-prefixed requisitions.

APP_STATUSES = ("queued", "running", "review_ready", "needs_answer", "needs_cover_letter", "needs_login", "captcha",
                "already_applied", "unavailable", "failed", "submitted", "oa", "interview", "offer",
                "rejected", "skipped")
ACTIVE_STATUSES = ("queued", "running")
# Statuses that mean the job is no longer waiting on you, so Pending is cleared.
SETTLED_STATUSES = ("queued", "running", "submitted", "oa", "interview", "offer", "rejected",
                    "already_applied", "unavailable")
# Already-submitted states: everything that can only happen after an application
# went out. `rejected` is an outcome, not an un-submit, and neither is an
# assessment, an interview or an offer -- so moving between these must never
# rewrite the submission date, which is what the ledger is ordered by.
SUBMITTED_STATUSES = ("submitted", "oa", "interview", "offer", "rejected")
# The outcome statuses you set by hand after submitting, in pipeline order. The
# engine never produces these: it stops at `submitted`, and what happens after
# that only arrives by email.
OUTCOME_STATUSES = ("submitted", "oa", "interview", "offer", "rejected")


# How long a write waits for another connection's lock before "database is locked".
# sqlite's default is 5s, which 8 pre-screen workers plus the UI's polling outran.
BUSY_TIMEOUT_S = 30


class Store:
    def __init__(self, path: str | Path, migrate: bool = True):
        """Open the database.

        `migrate=False` is for extra connections a background worker opens while the
        server's own Store (which already created the schema and ran the migrations)
        is alive. Opening with `migrate=True` writes on every open (the Codex-retire
        UPDATE, the event backfill), so doing it once per job made parallel workers
        fight over the write lock.
        """
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False, timeout=BUSY_TIMEOUT_S)
        self.conn.row_factory = sqlite3.Row
        try:
            # WAL lets readers and one writer run at once; the setting is stored in
            # the file, so this only does work the first time.
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass    # another process holds it right now; rollback mode still works
        if migrate:
            self.conn.executescript(SCHEMA)
            self._migrate()

    def close(self) -> None:
        self.conn.close()

    def _migrate(self) -> None:
        """Add columns introduced after the first release and backfill them."""
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(jobs)")}
        if "review_json" not in cols:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN review_json TEXT")
            self.conn.commit()
        if "filter_reason" not in cols:
            self.conn.execute("ALTER TABLE jobs ADD COLUMN filter_reason TEXT")
            self.conn.commit()
        added = False
        for col, ddl in (("via", "TEXT NOT NULL DEFAULT 'hiringcafe'"), ("norm_url", "TEXT"), ("norm_key", "TEXT")):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")
                added = True
        # user_version tracks the norm_key formula; bump NORM_KEY_VERSION when it changes to force a recompute
        stale_formula = self.conn.execute("PRAGMA user_version").fetchone()[0] < NORM_KEY_VERSION
        if added or stale_formula or self.conn.execute("SELECT COUNT(*) FROM jobs WHERE norm_key IS NULL").fetchone()[0]:
            where = "" if stale_formula else " WHERE norm_key IS NULL"
            for row in self.conn.execute(f"SELECT id, job_json FROM jobs{where}").fetchall():
                j = json.loads(row["job_json"])
                job = Job(**{k: v for k, v in j.items() if k in Job.__dataclass_fields__ and k != "raw"})
                self.conn.execute("UPDATE jobs SET norm_url = ?, norm_key = ?, via = ? WHERE id = ?",
                                  (job.norm_url(), job.norm_key(), job.via, row["id"]))
            self.conn.executescript("CREATE INDEX IF NOT EXISTS jobs_norm_url ON jobs(norm_url); CREATE INDEX IF NOT EXISTS jobs_norm_key ON jobs(norm_key);")
            self.conn.execute(f"PRAGMA user_version = {NORM_KEY_VERSION}")
            self.conn.commit()

        if "settings_json" not in {r[1] for r in self.conn.execute("PRAGMA table_info(applications)")}:
            self.conn.execute("ALTER TABLE applications ADD COLUMN settings_json TEXT")
            self.conn.commit()

        # screenings gained a column after the first release; CREATE TABLE IF NOT
        # EXISTS cannot add it to a database that already has the table.
        if "intern_return_requirement" not in {r[1] for r in self.conn.execute("PRAGMA table_info(screenings)")}:
            with self.conn:
                self.conn.execute("ALTER TABLE screenings ADD COLUMN intern_return_requirement TEXT")

        app_columns = {r[1] for r in self.conn.execute("PRAGMA table_info(applications)")}
        if "submitted_at" not in app_columns:
            with self.conn:
                self.conn.execute("ALTER TABLE applications ADD COLUMN submitted_at TEXT")
                self.conn.execute("ALTER TABLE applications ADD COLUMN submitted_at_estimated INTEGER NOT NULL DEFAULT 0")
                # Older releases tracked only the last update, not the actual submission.
                self.conn.execute("UPDATE applications SET submitted_at=updated_at, submitted_at_estimated=1 WHERE status='submitted'")

        self._backfill_application_events()

        # Retire manual Codex claims without starting work in a different browser.
        # Results, artifacts, answers and completed statuses remain intact.
        with self.conn:
            self.conn.execute("""UPDATE applications SET engine=?, session_id=NULL,
                summary=CASE WHEN status IN ('queued','running') THEN ? ELSE summary END,
                status=CASE WHEN status IN ('queued','running') THEN 'failed' ELSE status END
                WHERE engine=?""", (CODEX,
                "Manual Codex was retired. Click Run again to continue with the automatic browser; sign in there if needed.",
                LEGACY_CODEX))

    # ----- writes --------------------------------------------------------
    def upsert_many(self, jobs: list[Job], run_id: str,
                    rejection_reasons: Optional[dict[str, str]] = None) -> list[Job]:
        """Insert unseen jobs, touch seen ones. Returns the jobs that were new."""
        now = utc_now()
        now_iso = now.isoformat(timespec="seconds")
        local_date = now.astimezone().strftime("%Y-%m-%d")
        new: list[Job] = []
        cur = self.conn.cursor()
        from jobFilter.duplicates import classify
        matched_rows: set[str] = set()
        for job in jobs:
            reason = (rejection_reasons or {}).get(job.id)
            nurl, nkey = job.norm_url(), job.norm_key()
            # Reuse records only with authoritative identity evidence. Title/location
            # similarities are grouped reversibly in the UI, never merged on ingestion.
            matches = cur.execute(
                "SELECT id, filter_reason, apply_url, norm_url FROM jobs WHERE id = ? "
                "OR (dedup_key = ? AND via = ? AND norm_url IS NULL AND ? IS NULL) "
                "OR (norm_url IS NOT NULL AND norm_url = ?) ORDER BY first_seen, id",
                (job.id, job.dedup_key, job.via, nurl, nurl)).fetchall()
            row = next((r for r in matches if r['id'] == job.id), None)
            if row is None:
                row = next((r for r in matches if (classify({'apply_url': job.apply_url}, dict(r)) or {}).get('match_type') == 'exact'), None)
                if row is None and nurl is None:
                    row = next(iter(matches), None)
            if row:
                if job.via in ('applyguy', 'speedyapply') and row['id'] != job.id:
                    # This supplemental list has no experience/sponsorship facts;
                    # matching it must not clear another source's rule exclusion.
                    cur.execute("UPDATE jobs SET last_seen=?, seen_count=seen_count+1 WHERE id=?", (now_iso, row['id']))
                    continue
                if not reason:
                    matched_rows.add(row["id"])
                if row["id"] in matched_rows or (row["id"] != job.id and not row["filter_reason"]):
                    reason = None
                cur.execute("UPDATE jobs SET last_seen = ?, seen_count = seen_count + 1 WHERE id = ?",
                            (now_iso, row["id"]))
                cur.execute("UPDATE jobs SET filter_reason=? WHERE id=?", (reason, row["id"]))
                continue
            cur.execute(
                """INSERT INTO jobs (id, dedup_key, first_seen, first_seen_date, last_seen, first_run_id,
                                     published_at, published_millis, title, company, location,
                                     apply_url, hc_url, visa_hint, via, norm_url, norm_key, job_json)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (job.id, job.dedup_key, now_iso, local_date, now_iso, run_id,
                 job.published_at, job.published_millis, job.title, job.company, job.location,
                 job.apply_url, job.hc_url,
                 None if job.visa_sponsorship is None else int(job.visa_sponsorship),
                 job.via, nurl, nkey, json.dumps(job.to_dict())),
            )
            new.append(job)
            cur.execute("UPDATE jobs SET filter_reason=? WHERE id=?", (reason, job.id))
            if not reason:
                matched_rows.add(job.id)
        self.conn.commit()
        return new

    def record_run(self, run_id: str, search_state: dict[str, Any], fetched: int, kept: int, new_jobs: int) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO runs (run_id, started_at, fetched, kept, new_jobs, search_state_json) VALUES (?,?,?,?,?,?)",
            (run_id, utc_now().isoformat(timespec="seconds"), fetched, kept, new_jobs, json.dumps(search_state)),
        )
        self.conn.commit()

    # ----- reads ---------------------------------------------------------
    def query(self, since_hours: Optional[float] = None, date: Optional[str] = None,
              limit: Optional[int] = None) -> list[dict[str, Any]]:
        """Jobs first seen in the last `since_hours`, or on local `date` (YYYY-MM-DD), or all."""
        sql = "SELECT * FROM jobs"
        params: list[Any] = []
        if since_hours is not None:
            sql += " WHERE first_seen >= ?"
            params.append((utc_now() - timedelta(hours=since_hours)).isoformat(timespec="seconds"))
        elif date:
            sql += " WHERE first_seen_date = ?"
            params.append(date)
        sql += " ORDER BY first_seen DESC, published_millis DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        rows = [self._row(r) for r in self.conn.execute(sql, params).fetchall()]
        screens = self.screening_map([r["id"] for r in rows]) if rows else {}
        for r in rows:
            r["screening"] = screens.get(r["id"])
            r["review"] = assess(r)
        return rows

    def dates(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT first_seen_date AS date, COUNT(*) AS count FROM jobs GROUP BY first_seen_date ORDER BY date DESC"
        ).fetchall()
        return [dict(r) for r in rows]

    def get(self, job_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if not row:
            return None
        result = self._row(row)
        result["screening"] = self.screening_map([job_id]).get(job_id)
        result["review"] = assess(result)
        return result

    def save_job_review(self, job_id: str, changes: dict) -> dict:
        validate_changes(changes)
        row = self.get(job_id)
        if not row:
            raise ValueError("Unknown job")
        if changes.get("pending"):
            app = self.get_application(job_id)
            if app and app["status"] in SETTLED_STATUSES:
                raise ValueError("Only an unfinished, inactive job can be marked pending. Stop an active attempt first.")
        saved = {**row["review_overrides"], **changes}
        if "custom_tags" in saved:
            saved["custom_tags"] = list(dict.fromkeys(t.strip() for t in saved["custom_tags"]))
        self.conn.execute("UPDATE jobs SET review_json=? WHERE id=?", (json.dumps(saved), job_id))
        self.conn.commit()
        return self.get(job_id)

    def _clear_pending(self, job_id: str) -> None:
        """Part of the caller's transaction; preserve all other review overrides."""
        self.conn.execute("UPDATE jobs SET review_json=json_remove(review_json, '$.pending') WHERE id=?", (job_id,))

    def duplicate_candidates(self) -> list[dict[str, Any]]:
        """Visible listings plus application history, even if a later rule excluded it."""
        return [dict(r) for r in self.conn.execute(
            "SELECT j.id, j.via, j.company, j.title, j.location, j.first_seen, j.apply_url, a.status AS app_status "
            "FROM jobs j LEFT JOIN applications a ON a.job_id = j.id "
            "WHERE j.filter_reason IS NULL OR a.status IS NOT NULL").fetchall()]

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]

    def runs(self, limit: int = 50) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT run_id, started_at, fetched, kept, new_jobs FROM runs ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ----- screenings ------------------------------------------------------
    def save_screening(self, job_id: str, data: dict[str, Any]) -> None:
        self.conn.execute(
            """INSERT OR REPLACE INTO screenings (job_id, status, verdict, statement, requires_citizenship, new_grad_fit,
                                                  intern_return_requirement,
                                                  fit_score, summary, evidence_json, sources_json, model, cost_usd, screened_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (job_id, data.get("status", "ok"), data.get("verdict"), data.get("statement"),
             None if data.get("requires_citizenship") is None else int(bool(data["requires_citizenship"])),
             None if data.get("new_grad_fit") is None else int(bool(data["new_grad_fit"])),
             data.get("intern_return_requirement"),
             data.get("fit_score"), data.get("summary"), json.dumps(data.get("evidence") or []),
             json.dumps(data.get("sources") or []), data.get("model"), data.get("cost_usd"), _iso()))
        self.conn.commit()

    def save_description(self, job_id: str, text: str) -> None:
        """Keep a posting body once something has paid the request for it.

        The pre-screen and the screening both fetch bodies; storing the text means the
        local score can read the posting instead of guessing from a title, and a later
        screening does not re-download it. Compressed, capped at 20k characters.
        """
        from jobFilter import scoring
        if not (text or "").strip():
            return
        self.conn.execute(
            "INSERT OR REPLACE INTO descriptions (job_id, body, chars, fetched_at) VALUES (?,?,?,?)",
            (job_id, scoring.pack(text), len(text), _iso()))
        self.conn.commit()

    def description(self, job_id: str) -> str:
        from jobFilter import scoring
        row = self.conn.execute("SELECT body FROM descriptions WHERE job_id = ?", (job_id,)).fetchone()
        return scoring.unpack(row["body"]) if row else ""

    def description_map(self, job_ids: list[str]) -> dict[str, str]:
        from jobFilter import scoring
        if not job_ids:
            return {}
        out: dict[str, str] = {}
        for chunk in (job_ids[i:i + 400] for i in range(0, len(job_ids), 400)):
            sql = f"SELECT job_id, body FROM descriptions WHERE job_id IN ({','.join('?' * len(chunk))})"
            for r in self.conn.execute(sql, chunk):
                out[r["job_id"]] = scoring.unpack(r["body"])
        return out

    def company_verdicts(self) -> dict[str, str]:
        """Every cached company sponsorship verdict, keyed by normalized company name."""
        return {r["company_key"]: r["verdict"]
                for r in self.conn.execute("SELECT company_key, verdict FROM company_sponsorship")}

    def screening_map(self, job_ids: Optional[list[str]] = None) -> dict[str, dict[str, Any]]:
        sql = "SELECT * FROM screenings"
        params: list[Any] = []
        if job_ids is not None:
            if not job_ids:
                return {}
            sql += f" WHERE job_id IN ({','.join('?' * len(job_ids))})"
            params = list(job_ids)
        out = {}
        for r in self.conn.execute(sql, params).fetchall():
            d = dict(r)
            d["evidence"] = json.loads(d.pop("evidence_json") or "[]")
            d["sources"] = json.loads(d.pop("sources_json") or "[]")
            out[d["job_id"]] = d
        return out

    def unscreened(self, limit: int = 50, since_hours: Optional[float] = None,
                   unread_only: bool = False) -> list[dict[str, Any]]:
        """Jobs that passed the rules and have no screening verdict.

        `unread_only` also drops the ones whose posting body is already stored.
        A clear pre-screen deliberately stores no screening row (see
        prescreen.py), so without this the automatic pre-screen would re-fetch
        every posting it has already read, on every scan, forever.
        """
        sql = "SELECT j.* FROM jobs j LEFT JOIN screenings s ON s.job_id = j.id WHERE s.job_id IS NULL AND j.filter_reason IS NULL"
        params: list[Any] = []
        if unread_only:
            sql += " AND NOT EXISTS (SELECT 1 FROM descriptions d WHERE d.job_id = j.id)"
        if since_hours is not None:
            sql += " AND j.first_seen >= ?"
            params.append((utc_now() - timedelta(hours=since_hours)).isoformat(timespec="seconds"))
        sql += " ORDER BY j.first_seen DESC LIMIT ?"
        params.append(limit)
        return [self._row(r) for r in self.conn.execute(sql, params).fetchall()]

    def screening_cost_per_job(self, limit: int = 200) -> dict[str, Any]:
        """Average cost of a recent screening, for pricing the per-scan cap.

        Recent rather than lifetime, so changing the screening model is
        reflected rather than averaged away. `average` is None until something
        has been screened with a recorded cost, and the caller shows no
        estimate rather than inventing one.
        """
        rows = self.conn.execute(
            "SELECT cost_usd FROM screenings WHERE cost_usd IS NOT NULL AND cost_usd > 0 "
            "ORDER BY screened_at DESC LIMIT ?", (limit,)).fetchall()
        costs = [r["cost_usd"] for r in rows]
        return {"average": (sum(costs) / len(costs)) if costs else None, "samples": len(costs)}

    def company_sponsorship(self, company_key: str, max_age_days: float = 30) -> Optional[dict[str, Any]]:
        r = self.conn.execute("SELECT * FROM company_sponsorship WHERE company_key = ?", (company_key,)).fetchone()
        if not r:
            return None
        age = (utc_now() - datetime.fromisoformat(r["updated_at"])).total_seconds() / 86400
        if age > max_age_days:
            return None
        d = dict(r)
        d["evidence"] = json.loads(d.pop("evidence_json") or "[]")
        d["sources"] = json.loads(d.pop("sources_json") or "[]")
        return d

    def save_company_sponsorship(self, company_key: str, company: str, verdict: str,
                                 evidence: list[str], sources: list[str]) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO company_sponsorship (company_key, company, verdict, evidence_json, sources_json, updated_at) VALUES (?,?,?,?,?,?)",
            (company_key, company, verdict, json.dumps(evidence), json.dumps(sources), _iso()))
        self.conn.commit()

    # ----- applications --------------------------------------------------
    def application_launch_defaults(self, defaults: dict[str, Any]) -> dict[str, Any]:
        """Preselect the last launch choices, keeping each provider's own model.

        Use creation order: retrying or updating an old application must not
        replace the choices from a more recently started application.
        """
        result = dict(defaults)
        latest = []
        for engine, keys in ((CLAUDE, ("model",)), (CODEX, ("codex_model", "codex_reasoning_effort"))):
            row = self.conn.execute(
                "SELECT engine, settings_json, created_at, rowid FROM applications "
                "WHERE engine=? AND settings_json IS NOT NULL AND settings_json != 'null' "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1", (engine,)).fetchone()
            if row:
                settings = json.loads(row["settings_json"])
                result.update({key: settings[key] for key in keys if key in settings})
                latest.append(row)
        if latest:
            result["engine"] = max(latest, key=lambda r: (r["created_at"], r["rowid"]))["engine"]
        return result

    def _backfill_application_events(self) -> None:
        """Give applications that predate the events table a starting timeline.

        Without this the feature reads as broken for the first 280 records: every
        one of them would show an empty timeline next to a status it plainly reached
        somehow. The rows are marked `source='backfill'` because they are
        reconstructed from two columns, not observed -- a record that is now
        `rejected` gets a submission event dated `submitted_at` and a rejection
        dated `updated_at`, which is the most the old schema can support.
        """
        rows = self.conn.execute(
            "SELECT job_id, status, submitted_at, updated_at, created_at FROM applications a "
            "WHERE NOT EXISTS (SELECT 1 FROM application_events e WHERE e.job_id = a.job_id)").fetchall()
        if not rows:
            return
        with self.conn:
            for r in rows:
                status, submitted_at = r["status"], r["submitted_at"]
                fallback = r["updated_at"] or r["created_at"]
                # A handful of imported records carry no date at all (the old ledger
                # listed a rejection with no application date). Dating their event
                # "now" would invent a day they were rejected, which is worse than
                # an empty timeline next to an honest status.
                if not (submitted_at or fallback):
                    continue
                if status in SUBMITTED_STATUSES and submitted_at:
                    self.log_application_event(r["job_id"], "submitted", None, None, "backfill", submitted_at)
                    if status != "submitted":
                        self.log_application_event(r["job_id"], status, "submitted", None, "backfill", fallback)
                else:
                    self.log_application_event(r["job_id"], status, None, None, "backfill", fallback)

    # ----- application events ----------------------------------------------
    # `applications` keeps only the latest status, so until this existed the ledger
    # could say "rejected, updated Dec 2" and nothing else: the day it was sent, the
    # day the assessment arrived and the day it died were all the same column,
    # overwritten in place. Every status change now also appends a row here, which is
    # what makes a timeline -- and what makes "how long until I hear back" answerable.
    def log_application_event(self, job_id: str, to_status: str, from_status: Optional[str] = None,
                              note: Optional[str] = None, source: str = "you",
                              at: Optional[str] = None) -> None:
        self.conn.execute(
            "INSERT INTO application_events (job_id, from_status, to_status, note, source, at) VALUES (?,?,?,?,?,?)",
            (job_id, from_status, to_status, (note or "").strip() or None, source, at or _iso()))

    def _log_if_changed(self, job_id: str, current: Optional[dict[str, Any]], to_status: Optional[str],
                        note: Optional[str] = None, source: str = "you") -> None:
        """Append an event only when the status actually moved.

        Re-saving a note, or an engine writing the same status twice, is not a
        pipeline event; recording it would bury the three that matter.
        """
        if not to_status:
            return
        from_status = current["status"] if current else None
        if from_status == to_status:
            return
        self.log_application_event(job_id, to_status, from_status, note, source)

    def application_events(self, job_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.conn.execute(
            "SELECT * FROM application_events WHERE job_id = ? ORDER BY at, id", (job_id,)).fetchall()]

    def application_event_map(self, job_ids: Optional[list[str]] = None) -> dict[str, list[dict[str, Any]]]:
        """Every application's timeline in one query, for the list view and the export."""
        sql = "SELECT * FROM application_events"
        params: list[Any] = []
        if job_ids is not None:
            if not job_ids:
                return {}
            sql += f" WHERE job_id IN ({','.join('?' for _ in job_ids)})"
            params = list(job_ids)
        sql += " ORDER BY at, id"
        out: dict[str, list[dict[str, Any]]] = {}
        for r in self.conn.execute(sql, params).fetchall():
            out.setdefault(r["job_id"], []).append(dict(r))
        return out

    def queue_application(self, job_id: str, engine: str = CLAUDE, settings: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        validate_engine(engine)
        existing = self.get_application(job_id)
        if existing and existing["engine"] != engine:
            raise ValueError("An existing application keeps its original engine; use Retry to continue it.")
        if existing and existing["status"] == "running":
            raise ValueError("Application is already running")
        from jobFilter.profile import application_settings
        if existing and settings is not None:
            raise ValueError("Existing applications keep their launch settings; use Retry to continue.")
        chosen = existing.get("settings") if existing else application_settings({**(settings or {}), "engine": engine})
        if not existing and engine == CODEX and not chosen["codex_model"]:
            raise ValueError("Choose a GPT model before starting the application")
        now = _iso()
        self.conn.execute(
            """INSERT INTO applications (job_id, status, engine, created_at, updated_at, settings_json)
               VALUES (?, 'queued', ?, ?, ?, ?)
               ON CONFLICT(job_id) DO UPDATE SET status='queued', engine=excluded.engine, updated_at=excluded.updated_at""",
            (job_id, engine, now, now, json.dumps(chosen) if chosen else None))
        # Queuing is your click ("Prepare application"); what the worker does to it afterwards is the engine's.
        self._log_if_changed(job_id, existing, "queued")
        self._clear_pending(job_id)
        self.conn.commit()
        return self.get_application(job_id)

    def mark_submitted(self, job_id: str, note: Optional[str] = None) -> dict[str, Any]:
        """Record an external submission without queuing an application worker."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if not self.get(job_id):
                raise ValueError("Unknown job")
            current = self.get_application(job_id)
            if current and current["status"] in ("queued", "running"):
                raise ValueError("Wait for the active application attempt to finish before marking submitted.")
            now = _iso()
            self.conn.execute(
                """INSERT INTO applications (job_id, status, engine, created_at, updated_at, submitted_at, note, summary)
                   VALUES (?, 'submitted', 'manual', ?, ?, ?, ?, 'Marked submitted manually.')
                   ON CONFLICT(job_id) DO UPDATE SET status='submitted', updated_at=excluded.updated_at,
                   submitted_at=COALESCE(applications.submitted_at, excluded.submitted_at),
                   note=COALESCE(excluded.note, applications.note)""",
                (job_id, now, now, now, note))
            self._log_if_changed(job_id, current, "submitted", note)
            self._clear_pending(job_id)
            self.conn.execute("UPDATE questions SET status='superseded' WHERE job_id=? AND status='open'", (job_id,))
        return self.get_application(job_id)

    def mark_unavailable(self, job_id: str, note: Optional[str] = None) -> dict[str, Any]:
        """Record that the posting is closed (or was applied to elsewhere). Stop an active attempt first."""
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            if not self.get(job_id):
                raise ValueError("Unknown job")
            current = self.get_application(job_id)
            if current and current["status"] in ACTIVE_STATUSES:
                raise ValueError("Stop the active application attempt before marking the job unavailable.")
            now = _iso()
            self.conn.execute(
                """INSERT INTO applications (job_id, status, engine, created_at, updated_at, note, summary)
                   VALUES (?, 'unavailable', 'manual', ?, ?, ?, 'Marked unavailable by you.')
                   ON CONFLICT(job_id) DO UPDATE SET status='unavailable', updated_at=excluded.updated_at,
                   summary=excluded.summary, note=COALESCE(excluded.note, applications.note)""",
                (job_id, now, now, note))
            self._log_if_changed(job_id, current, "unavailable", note)
            self._clear_pending(job_id)
            self.conn.execute("UPDATE questions SET status='superseded' WHERE job_id=? AND status='open'", (job_id,))
        return self.get_application(job_id)

    def clear_unavailable(self, job_id: str) -> Optional[dict[str, Any]]:
        """Undo the unavailable mark: a record that only held the mark goes away; an attempt becomes skipped."""
        current = self.get_application(job_id)
        if not current or current["status"] not in ("unavailable", "already_applied"):
            raise ValueError("This job is not marked unavailable.")
        if current["engine"] == "manual":
            self.delete_application(job_id)
            return None
        self.update_application(job_id, status="skipped", summary="Unavailable mark cleared. Run again to retry.")
        return self.get_application(job_id)

    def delete_application(self, job_id: str) -> bool:
        """Forget an application and its questions. The job itself stays."""
        with self.conn:
            self.conn.execute("DELETE FROM questions WHERE job_id=?", (job_id,))
            self.conn.execute("DELETE FROM application_events WHERE job_id=?", (job_id,))
            return self.conn.execute("DELETE FROM applications WHERE job_id=?", (job_id,)).rowcount > 0

    def update_application(self, job_id: str, source: str = "you", **fields: Any) -> None:
        """Change an application's columns, appending an event when the status moves.

        `source` says who moved it ("you" from the UI, "engine" from a worker) and is
        only used for the event row; it is never a column.
        """
        if "status" in fields and fields["status"] not in APP_STATUSES:
            raise ValueError(f"bad status {fields['status']}")
        if "result" in fields:
            fields["result_json"] = json.dumps(fields.pop("result"))
        fields["updated_at"] = _iso()
        current = self.get_application(job_id) if "status" in fields else None
        if fields.get("status") == "submitted":
            # Re-submitting after the attempt reopened refreshes the date, but
            # coming back from `rejected` keeps the original submission date.
            if current and current["status"] not in SUBMITTED_STATUSES:
                fields["submitted_at"] = fields["updated_at"]
                fields["submitted_at_estimated"] = 0
        elif fields.get("status") in SUBMITTED_STATUSES and current and not current.get("submitted_at"):
            # An outcome recorded on a row that never had a submission date -- an
            # imported record, or a rejection entered before the submission was --
            # still needs one, or the ledger sorts it to the bottom with the queue.
            fields["submitted_at"] = current.get("updated_at") or fields["updated_at"]
            fields["submitted_at_estimated"] = 1
        self._log_if_changed(job_id, current, fields.get("status"), fields.get("note"), source)
        cols = ", ".join(f"{k} = ?" for k in fields)
        self.conn.execute(f"UPDATE applications SET {cols} WHERE job_id = ?", (*fields.values(), job_id))
        if fields.get("status") in SETTLED_STATUSES:
            self._clear_pending(job_id)
        self.conn.commit()

    def bump_attempts(self, job_id: str) -> None:
        self.conn.execute("UPDATE applications SET attempts = attempts + 1, updated_at = ? WHERE job_id = ?", (_iso(), job_id))
        self.conn.commit()

    def get_application(self, job_id: str) -> Optional[dict[str, Any]]:
        row = self.conn.execute(
            "SELECT a.*, j.job_json, j.hc_url FROM applications a JOIN jobs j ON j.id = a.job_id WHERE a.job_id = ?",
            (job_id,)).fetchone()
        return self._app_row(row) if row else None

    def list_applications(self, status: Optional[str] = None) -> list[dict[str, Any]]:
        sql = "SELECT a.*, j.job_json, j.hc_url FROM applications a JOIN jobs j ON j.id = a.job_id"
        params: list[Any] = []
        if status:
            sql += " WHERE a.status = ?"
            params.append(status)
        sql += " ORDER BY a.submitted_at IS NULL, a.submitted_at DESC, a.updated_at DESC, a.job_id"
        return [self._app_row(r) for r in self.conn.execute(sql, params).fetchall()]

    def next_queued(self, engine: Optional[str] = None) -> Optional[dict[str, Any]]:
        engines = (validate_engine(engine),) if engine is not None else APPLICATION_ENGINES
        row = self.conn.execute(
            "SELECT a.*, j.job_json, j.hc_url FROM applications a JOIN jobs j ON j.id = a.job_id "
            f"WHERE a.status = 'queued' AND a.engine IN ({','.join('?' for _ in engines)}) ORDER BY a.updated_at ASC LIMIT 1", engines).fetchone()
        return self._app_row(row) if row else None

    def application_counts(self) -> dict[str, int]:
        rows = self.conn.execute("SELECT status, COUNT(*) FROM applications GROUP BY status").fetchall()
        return {r[0]: r[1] for r in rows}

    # ----- questions -------------------------------------------------------
    @staticmethod
    def _question_key(question: str, options=None) -> tuple:
        # Conservative identity: do not merge different prompts or choice sets.
        def normalize(text):
            return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip(" ?")
        return normalize(question), tuple(sorted({normalize(o) for o in options or []}))

    def _add_question(self, job_id: str, question: str, options=None) -> int:
        key = self._question_key(question, options)
        for q in self.questions(job_id=job_id, status="open"):
            if self._question_key(q["question"], q["options"]) == key:
                return q["id"]
        cur = self.conn.execute(
            "INSERT INTO questions (job_id, question, options, created_at) VALUES (?,?,?,?)",
            (job_id, question.strip(), json.dumps(options) if options else None, _iso()))
        return cur.lastrowid

    def add_question(self, job_id: str, question: str, options: Optional[list[str]] = None) -> int:
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            return self._add_question(job_id, question, options)

    def replace_open_questions(self, job_id: str, questions: list[dict]) -> None:
        """Called inside the result transaction; retain IDs for unchanged prompts."""
        keep = {self._add_question(job_id, q["question"], q.get("options"))
                for q in questions if q.get("question", "").strip()}
        for row in self.conn.execute(
                "SELECT id FROM questions WHERE job_id=? AND status='open'", (job_id,)).fetchall():
            if row["id"] not in keep:
                self.conn.execute("UPDATE questions SET status='superseded' WHERE id=?", (row["id"],))

    def answer_question(self, question_id: int, answer: str) -> Optional[dict[str, Any]]:
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            row = self.conn.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
            if row is None:
                return None
            q = self._q_row(row)
            key = self._question_key(q["question"], q["options"])
            # Resolve legacy duplicate rows too, so an invisible copy cannot block resuming.
            for other in self.conn.execute(
                    "SELECT * FROM questions WHERE job_id=? AND status='open'", (q["job_id"],)).fetchall():
                other = self._q_row(other)
                if self._question_key(other["question"], other["options"]) == key:
                    self.conn.execute("UPDATE questions SET answer=?, status='answered' WHERE id=?",
                                      (answer, other["id"]))
            self.conn.execute("UPDATE questions SET answer=?, status='answered' WHERE id=?", (answer, question_id))
            row = self.conn.execute("SELECT * FROM questions WHERE id=?", (question_id,)).fetchone()
        return self._q_row(row) if row else None

    def questions(self, job_id: Optional[str] = None, status: Optional[str] = None) -> list[dict[str, Any]]:
        sql, params = "SELECT * FROM questions", []
        clauses = []
        if job_id:
            clauses.append("job_id = ?"); params.append(job_id)
        if status:
            clauses.append("status = ?"); params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY id"
        result, seen = [], set()
        for row in self.conn.execute(sql, params).fetchall():
            q = self._q_row(row)
            key = (q["job_id"], self._question_key(q["question"], q["options"]))
            if q["status"] == "open":
                if key in seen:
                    continue
                seen.add(key)
            result.append(q)
        return result

    @staticmethod
    def _q_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["options"] = json.loads(d["options"]) if d.get("options") else None
        return d

    @staticmethod
    def _app_row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["settings"] = json.loads(d.pop("settings_json", None) or "null")
        d["job"] = json.loads(d.pop("job_json"))
        d["result"] = json.loads(d["result_json"]) if d.get("result_json") else None
        d.pop("result_json", None)
        return d

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        d["job"] = json.loads(d.pop("job_json"))
        d["review_overrides"] = json.loads(d.pop("review_json", None) or "{}")
        return d

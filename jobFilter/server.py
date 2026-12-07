"""Local web UI + JSON API over the SQLite store. Stdlib only.

    python -m jobFilter serve            # http://127.0.0.1:8765

Jobs:          GET /api/dates, /api/jobs?since=24|date=YYYY-MM-DD, /api/job?id=, /api/runs
Scanning:      GET/POST /api/scan (status / start with saved settings)
Pre-screen:    GET/POST /api/prescreen (status / start; free, no model: reads postings and rejects stated bars)
Screening:     POST /api/screen {job_id}, /api/screen-batch {job_ids} (background; /api/jobs rows carry `screening`)
Applications:  GET /api/engine, /api/applications?status=, /api/application?id=, /api/log?id=&lines=,
                   /api/applications/export?format=xlsx|csv&status=
               POST /api/applications/queue {job_id}, /status {job_id,status,note}, /retry {job_id},
                    /stop {job_id}, /delete {job_id}, /unavailable {job_id,unavailable,note}
               POST /api/questions/answer {id, answer, save}
Profile:       GET/POST /api/profile, GET/POST /api/settings {model,max_turns}, GET /api/answers, POST /api/answers {question,answer}, POST /api/answers/delete {id}
Files:         GET /api/file?path=   (screenshots, logs, cover letters under data/apply only)
"""
from __future__ import annotations

import json
import mimetypes
import shutil
import threading
import urllib.parse
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from jobFilter import apply_engine, cover_letter, duplicates, profile as prof
from jobFilter.store import ACTIVE_STATUSES, APP_STATUSES, Store
from jobFilter import application_state, scans

STATIC_DIR = Path(__file__).parent / "static"
# Ceiling for one pre-screen run. It costs no money, only one HTTP request per
# posting, so this is a politeness and runtime bound rather than a budget.
PRESCREEN_LIMIT = 1000


def _attach_scores(store: Store, rows: list[dict[str, Any]]) -> None:
    """Add `ranking` to every row: points, the five parts, and a sentence each.

    Computed on read rather than stored, so a new screening result, a rewritten
    resume or a freshly read posting changes the order immediately and nothing has
    to be reindexed.
    """
    from jobFilter import scoring
    from jobFilter.duplicates import company_key
    vocabularies = scoring.resume_vocabularies()
    bodies = store.description_map([r["id"] for r in rows])
    verdicts = store.company_verdicts()
    for r in rows:
        r["ranking"] = scoring.explain(
            r, vocabularies=vocabularies, description=bodies.get(r["id"], ""),
            company_verdict=verdicts.get(company_key(r["job"].get("company") or "")))
        # The resume the posting's own text matches best, which is a better answer
        # than the title-keyword rule when the body has been read.
        if r["ranking"]["resume"] and bodies.get(r["id"]):
            r["resume_auto"] = r["ranking"]["resume"]


def make_handler(store: Store, config_path: Path | None = None):
    config_path = config_path or Path(__file__).resolve().parent.parent / "setup" / "search.json"
    scanner = scans.Controller(store.path, config_path)
    screening_jobs = set()
    screening_lock = threading.Lock()
    # Free pre-screen (no model): one run at a time, progress read by polling.
    prescan = {"running": False, "done": 0, "total": 0, "counts": {}, "blocked": [],
               "message": "Read the postings of unscreened jobs and reject the ones whose text states a bar.",
               "finished_at": None}
    prescan_lock = threading.Lock()
    def screening_running(job_id):
        with screening_lock:
            return job_id in screening_jobs
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            if "/api/" in (args[0] if args else ""):
                return
            super().log_message(fmt, *args)

        # ----- helpers ------------------------------------------------
        def _send(self, status: int, body: bytes, ctype: str,
                  headers: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj: Any, status: int = 200) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _body(self) -> dict[str, Any]:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                return json.loads(raw or b"{}")
            except ValueError:
                return {}

        # ----- GET ----------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            url = urllib.parse.urlparse(self.path)
            q = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
            p = url.path
            try:
                if p in ("/", "/index.html"):
                    self._send(200, (STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
                elif p in ("/static/app.js", "/static/styles.css"):
                    content_type = "text/javascript" if p.endswith(".js") else "text/css"
                    self._send(200, (STATIC_DIR / Path(p).name).read_bytes(), content_type + "; charset=utf-8")
                elif p == "/api/dates":
                    self._json(store.dates())
                elif p == "/api/jobs":
                    since = q.get("since")
                    # "top" ignores the date window: the point of the ranked view is the
                    # best of everything still open, not the best of one day.
                    top = q.get("top") == "1"
                    rows = store.query() if top else store.query(
                        since_hours=float(since) if since else None, date=q.get("date"))
                    if q.get("pending") == "1":
                        rows = [r for r in rows if r["review"]["pending"]]
                    apps = {a["job_id"]: a["status"] for a in store.list_applications()}
                    same = duplicates.find(rows, store.duplicate_candidates())
                    for r in rows:
                        r["app_status"] = apps.get(r["id"])
                        r["screening_running"] = screening_running(r["id"])
                        r["duplicates"] = same.get(r["id"], [])
                        r["resume_auto"] = prof.job_resume(r["job"])[0]
                    _attach_scores(store, rows)
                    if top:
                        # Sorting happens here, not in the browser: the view is a slice
                        # of 822 jobs, so re-sorting the slice would rank the wrong set.
                        key = {"eligible": "eligible", "match": "match"}.get(q.get("sort"), "score")
                        rows = [r for r in rows if not r.get("filter_reason") and not r.get("app_status")]
                        rows.sort(key=lambda r: (-(r["ranking"][key]), -(r["ranking"]["score"]),
                                                 r["job"].get("company") or ""))
                        rows = rows[:int(q.get("limit") or 150)]
                    self._json(rows)
                elif p == "/api/job":
                    row = store.get(q.get("id", ""))
                    if row:
                        row["screening_running"] = screening_running(row["id"])
                    self._json(row or {"error": "not found"}, 200 if row else 404)
                elif p == "/api/runs":
                    self._json(store.runs())
                elif p == "/api/scan":
                    self._json(scanner.status())
                elif p == "/api/prescreen":
                    with prescan_lock:
                        state = dict(prescan)
                    state["pending"] = len(store.unscreened(limit=PRESCREEN_LIMIT))
                    self._json(state)
                elif p == "/api/engine":
                    st = apply_engine.engine_status()
                    st["launch_settings"] = store.application_launch_defaults(st["settings"])
                    st["counts"] = store.application_counts()
                    st["open_questions"] = len(store.questions(status="open"))
                    self._json(st)
                elif p == "/api/applications/export":
                    # The ledger as a file: the postings expire and this database is
                    # one file on one laptop, so the record of what was actually sent
                    # has to be able to leave the app. Built in memory and streamed
                    # as a download rather than written to data/excel, so clicking it
                    # twice does not leave stale copies behind.
                    import io
                    from jobFilter import excel as xl
                    apps = store.list_applications(status=q.get("status"))
                    open_q: dict[str, int] = {}
                    for oq in store.questions(status="open"):
                        open_q[oq["job_id"]] = open_q.get(oq["job_id"], 0) + 1
                    events = store.application_event_map([a["job_id"] for a in apps])
                    for a in apps:
                        a["open_questions"] = open_q.get(a["job_id"], 0)
                        a["events"] = events.get(a["job_id"], [])
                    stamp = datetime.now().strftime("%Y-%m-%d")
                    label = q.get("status") or "all"
                    if q.get("format") == "csv":
                        # utf-8-sig: Excel reads a plain UTF-8 CSV as Latin-1 and
                        # mangles any non-ASCII company name.
                        body = xl.applications_csv(apps).encode("utf-8-sig")
                        ctype, ext = "text/csv; charset=utf-8", "csv"
                    else:
                        buf = io.BytesIO()
                        xl.applications_workbook(apps).save(buf)
                        body = buf.getvalue()
                        ctype = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                        ext = "xlsx"
                    self._send(200, body, ctype, {
                        "Content-Disposition": f'attachment; filename="applications-{label}-{stamp}.{ext}"'})
                elif p == "/api/applications":
                    apps = store.list_applications(status=q.get("status"))
                    open_q = {}
                    for oq in store.questions(status="open"):
                        open_q[oq["job_id"]] = open_q.get(oq["job_id"], 0) + 1
                    events = store.application_event_map([a["job_id"] for a in apps])
                    for a in apps:
                        a["open_questions"] = open_q.get(a["job_id"], 0)
                        a["events"] = events.get(a["job_id"], [])
                        a["review"] = store.get(a["job_id"])["review"]
                        a["resume_version"] = _resume_label(a)
                        a["cover_letter"] = _cover_letter(a)
                    self._json(apps)
                elif p == "/api/application":
                    a = store.get_application(q.get("id", ""))
                    if not a:
                        return self._json({"error": "not found"}, 404)
                    a["questions"] = store.questions(job_id=a["job_id"])
                    a["events"] = store.application_events(a["job_id"])
                    a["review"] = store.get(a["job_id"])["review"]
                    a["resume_version"] = _resume_label(a)
                    a["cover_letter"] = _cover_letter(a)
                    a["log"] = _tail(a.get("log_path"), 60)
                    self._json(a)
                elif p == "/api/log":
                    a = store.get_application(q.get("id", ""))
                    self._json({"lines": _tail(a.get("log_path") if a else None, int(q.get("lines", 200)))})
                elif p == "/api/profile":
                    # Raw, so the editor round-trips the file instead of saving
                    # back a copy with every `_` note stripped out.
                    self._json({"profile": prof.load_profile_raw(), "status": prof.status()})
                elif p == "/api/settings":
                    self._json(apply_engine.effective_settings())
                elif p == "/api/screening-settings":
                    from jobFilter import screen
                    from jobFilter.codex import find_codex
                    # This install's own measured cost, so the UI can price the
                    # per-scan cap instead of quoting a number from nowhere.
                    cost = store.screening_cost_per_job()
                    self._json({"settings": screen.screening_config(json.loads(config_path.read_text())),
                                "cost_per_job": cost["average"], "cost_samples": cost["samples"],
                                "codex_found": bool(find_codex()), "claude_found": bool(apply_engine.find_claude())})
                elif p == "/api/answers":
                    self._json(prof.load_answers())
                elif p == "/api/file":
                    path = Path(q.get("path", "")).resolve()
                    if not path.is_relative_to(application_state.APPLY_DIR.resolve()) or not path.exists():
                        return self._json({"error": "not found"}, 404)
                    ctype = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
                    self._send(200, path.read_bytes(), ctype)
                else:
                    self._json({"error": "not found"}, 404)
            except Exception as e:  # keep the server up; report the error
                self._json({"error": str(e)}, 500)

        # ----- POST ---------------------------------------------------
        def do_POST(self) -> None:  # noqa: N802
            p = urllib.parse.urlparse(self.path).path
            b = self._body()
            try:
                if p == "/api/scan":
                    self._json(scanner.start())
                elif p == "/api/prescreen":
                    # Scope is fixed: jobs that passed the search rules and
                    # have no screening yet -- the same set the paid screening
                    # would work through, read for free first.
                    from jobFilter import prescreen as pre
                    with prescan_lock:
                        if prescan["running"]:
                            return self._json({**prescan, "started": False})
                        rows = store.unscreened(limit=PRESCREEN_LIMIT)
                        if not rows:
                            prescan.update(message="Nothing to pre-screen: every job that passed the rules is screened.",
                                           done=0, total=0, counts={}, blocked=[])
                            return self._json({**prescan, "started": False})
                        prescan.update(running=True, done=0, total=len(rows), counts={}, blocked=[],
                                       finished_at=None, message=f"Reading {len(rows)} postings…")
                    def _go_prescreen(batch=rows):
                        local = None
                        try:
                            local = Store(store.path, migrate=False)
                            rules = json.loads(config_path.read_text()).get("rules", {})
                            def report(state):
                                with prescan_lock:
                                    prescan.update(done=state["done"], total=state["total"], counts=state["counts"],
                                                   message=f"Read {state['done']}/{state['total']} · {state['last'][:60]}")
                            result = pre.prescreen_batch(local, batch, progress=report, rules=rules)
                            c = result["counts"]
                            message = (f"Pre-screen complete · {c['blocked']} rejected from the posting text · "
                                       f"{c['clear']} need screening · {c['no_description']} unreadable"
                                       + (f" · {c['failed']} failed" if c["failed"] else ""))
                            with prescan_lock:
                                prescan.update(counts=c, blocked=result["blocked"], message=message)
                        except Exception as e:
                            with prescan_lock:
                                prescan.update(message=f"Pre-screen failed: {e}"[:300])
                        finally:
                            if local:
                                local.close()
                            with prescan_lock:
                                prescan.update(running=False, finished_at=scans.now())
                    threading.Thread(target=_go_prescreen, daemon=True).start()
                    with prescan_lock:
                        self._json({**prescan, "started": True})
                elif p == "/api/jobs/review":
                    self._json(store.save_job_review(b.get("job_id", ""), {k: v for k, v in b.items() if k != "job_id"}))
                elif p == "/api/screen":
                    from jobFilter import screen
                    row = store.get(b.get("job_id", ""))
                    if not row:
                        return self._json({"error": "unknown job"}, 404)
                    cfg = json.loads(config_path.read_text())
                    scfg = screen.screening_config(cfg)
                    with screening_lock:
                        if row["id"] in screening_jobs:
                            return self._json({"started": False, "running": True})
                        screening_jobs.add(row["id"])
                    def _go(r=row):
                        local = None
                        try:
                            local = Store(store.path, migrate=False)
                            screen.screen_job(local, r, scfg)
                        except Exception as e:
                            if local:
                                local.save_screening(r["id"], {"status": "failed", "summary": str(e)[:300], "model": screen.model_label(scfg)})
                        finally:
                            if local:
                                local.close()
                            with screening_lock:
                                screening_jobs.discard(r["id"])
                    try:
                        threading.Thread(target=_go, daemon=True).start()
                    except Exception:
                        with screening_lock:
                            screening_jobs.discard(row["id"])
                        raise
                    self._json({"started": True})
                elif p == "/api/screen-batch":
                    # Several jobs under one request so screen_batch can group
                    # them by company: the first job of a company fills the
                    # sponsorship cache and the rest reuse it, which measured
                    # $0.066 against $0.120 on this install.
                    from jobFilter import screen
                    ids = b.get("job_ids")
                    if not isinstance(ids, list) or not ids:
                        return self._json({"error": "job_ids must be a non-empty list"}, 400)
                    if len(ids) > 200:
                        return self._json({"error": "at most 200 jobs at a time"}, 400)
                    scfg = screen.screening_config(json.loads(config_path.read_text()))
                    rows, unknown = [], []
                    for job_id in dict.fromkeys(i for i in ids if isinstance(i, str)):
                        row = store.get(job_id)
                        (rows.append(row) if row else unknown.append(job_id))
                    with screening_lock:
                        # A job already being screened is skipped rather than
                        # screened twice; the caller is told which.
                        busy = [r["id"] for r in rows if r["id"] in screening_jobs]
                        rows = [r for r in rows if r["id"] not in screening_jobs]
                        screening_jobs.update(r["id"] for r in rows)
                    if not rows:
                        return self._json({"started": 0, "busy": busy, "unknown": unknown})
                    def _go_batch(batch=rows):
                        local = None
                        try:
                            local = Store(store.path, migrate=False)
                            screen.screen_batch(local, batch, scfg)
                        except Exception:
                            pass    # per-job failures are already saved by screen_batch
                        finally:
                            if local:
                                local.close()
                            with screening_lock:
                                screening_jobs.difference_update(r["id"] for r in batch)
                    try:
                        threading.Thread(target=_go_batch, daemon=True).start()
                    except Exception:
                        with screening_lock:
                            screening_jobs.difference_update(r["id"] for r in rows)
                        raise
                    self._json({"started": len(rows), "busy": busy, "unknown": unknown})
                elif p == "/api/applications/queue":
                    if not store.get(b.get("job_id", "")):
                        return self._json({"error": "unknown job"}, 404)
                    defaults = store.application_launch_defaults(apply_engine.effective_settings())
                    app = store.queue_application(b["job_id"], b.get("engine", defaults["engine"]),
                                                  {**defaults, **b.get("settings", {})})
                    apply_engine.start_worker(store.path)
                    self._json(app)
                elif p == "/api/applications/status":
                    if b.get("status") not in APP_STATUSES:
                        return self._json({"error": f"status must be one of {APP_STATUSES}"}, 400)
                    if b["status"] == "submitted":
                        return self._json(store.mark_submitted(b["job_id"], b.get("note")))
                    current = store.get_application(b["job_id"])
                    if not current:
                        return self._json({"error": "unknown application"}, 404)
                    if current["status"] in ACTIVE_STATUSES and b["status"] not in ACTIVE_STATUSES:
                        apply_engine.stop_application(store, b["job_id"], status=b["status"])
                    fields = {"status": b["status"]}
                    if "note" in b:
                        fields["note"] = b["note"]
                    store.update_application(b["job_id"], **fields)
                    self._json(store.get_application(b["job_id"]))
                elif p == "/api/applications/stop":
                    self._json(apply_engine.stop_application(store, b.get("job_id", "")))
                elif p == "/api/applications/delete":
                    current = store.get_application(b.get("job_id", ""))
                    if not current:
                        return self._json({"error": "unknown application"}, 404)
                    if current["status"] in ACTIVE_STATUSES:
                        apply_engine.stop_application(store, current["job_id"])
                    store.delete_application(current["job_id"])
                    shutil.rmtree(application_state.work_directory(current["job_id"], create=False), ignore_errors=True)
                    self._json({"deleted": True})
                elif p == "/api/applications/unavailable":
                    job_id = b.get("job_id", "")
                    if not b.get("unavailable", True):
                        self._json(store.clear_unavailable(job_id) or {"deleted": True})
                        return
                    current = store.get_application(job_id)
                    if current and current["status"] in ACTIVE_STATUSES:
                        apply_engine.stop_application(store, job_id, summary="Stopped: you marked the job unavailable.")
                    self._json(store.mark_unavailable(job_id, b.get("note")))
                elif p == "/api/applications/retry":
                    app = store.get_application(b["job_id"])
                    if not app or app["status"] == "running":
                        return self._json({"error": "Application missing or still running"}, 400)
                    if app["engine"] == "manual":
                        return self._json({"error": "This application was tracked manually and has no automated session to resume."}, 400)
                    store.update_application(b["job_id"], status="queued")
                    apply_engine.start_worker(store.path)
                    self._json(store.get_application(b["job_id"]))
                elif p == "/api/questions/answer":
                    qrow = store.answer_question(int(b["id"]), b.get("answer", ""))
                    if not qrow:
                        return self._json({"error": "unknown question"}, 404)
                    if b.get("save", True) and b.get("answer"):
                        prof.add_answer(qrow["question"], b["answer"])
                    requeued = apply_engine.requeue_if_answered(store, qrow["job_id"])
                    if requeued:
                        apply_engine.start_worker(store.path)
                    self._json({"question": qrow, "requeued": requeued})
                elif p == "/api/profile":
                    if not isinstance(b.get("profile"), dict):
                        return self._json({"error": "profile must be an object"}, 400)
                    prof.save_profile(b["profile"])
                    self._json({"ok": True, "status": prof.status()})
                elif p == "/api/settings":
                    self._json(prof.save_settings(b))
                elif p == "/api/bridge/start":
                    from jobFilter import bridge
                    bridge.ensure_running()
                    self._json(bridge.status())
                elif p == "/api/screening-settings":
                    from jobFilter import screen
                    self._json(screen.save_screening_settings(config_path, b))
                elif p == "/api/answers":
                    if not b.get("question"):
                        return self._json({"error": "question required"}, 400)
                    self._json(prof.add_answer(b["question"], b.get("answer", "")))
                elif p == "/api/answers/delete":
                    self._json({"deleted": prof.delete_answer(int(b["id"]))})
                else:
                    self._json({"error": "not found"}, 404)
            except ValueError as e:
                self._json({"error": str(e)}, 400)
            except Exception as e:
                self._json({"error": str(e)}, 500)

    return Handler


def _resume_label(app: dict[str, Any]) -> str:
    version, reason = prof.job_resume(app["job"], (app.get("settings") or {}).get("resume"))
    return f"{version.upper()} · {reason}"


def _cover_letter(app: dict[str, Any]) -> dict[str, Any]:
    letter = cover_letter.load(app["job_id"])
    return {k: letter[k] for k in ("status", "path", "reason", "notes") if k in letter}


def _tail(path: str | None, n: int) -> list[str]:
    if not path or not Path(path).exists():
        return []
    lines = Path(path).read_text(errors="replace").splitlines()
    return lines[-n:]


def serve(db_path: str | Path, host: str = "127.0.0.1", port: int = 8765) -> None:
    store = Store(db_path)
    if store.application_counts().get("queued"):
        apply_engine.start_worker(store.path)
    httpd = ThreadingHTTPServer((host, port), make_handler(store))
    print(f"jobFilter UI: http://{host}:{port}  (db: {db_path}, {store.count()} jobs)  Ctrl+C to stop")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        store.close()

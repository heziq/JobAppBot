"""Exporting the application ledger.

The jobs export answers "what should I read next"; this one answers "what have I
sent, and where does it stand". It has to include the applications imported from
the old dashboard, which are deliberately hidden from the Jobs tab -- a ledger
missing the first 180 entries is not a ledger.
"""
import json
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from jobFilter import excel, profile, server
from jobFilter.models import Job
from jobFilter.store import Store
from jobFilter.suitability import IMPORTED_HISTORY_REASON

import openpyxl


def app_row(job_id="j1", title="Software Engineer", company="Example", **over):
    job = {"title": title, "company": company, "location": "Austin, TX",
           "workplace_type": "Hybrid", "apply_url": f"https://example.com/{job_id}", "via": "greenhouse"}
    base = {"job_id": job_id, "job": job, "status": "submitted", "engine": "manual",
            "submitted_at": "2026-11-20T18:04:11+00:00", "updated_at": "2026-11-20T18:04:11+00:00",
            "attempts": 0, "note": None, "summary": "Marked submitted manually.",
            "submitted_at_estimated": 0}
    base.update(over)
    return base


class FlattenTests(unittest.TestCase):
    def test_the_columns_a_ledger_needs(self):
        flat = excel.flatten_application(app_row())
        self.assertEqual(flat["submitted"], "2026-11-20 18:04")
        self.assertEqual((flat["status"], flat["company"], flat["title"]), ("submitted", "Example", "Software Engineer"))
        self.assertEqual(flat["engine"], "manual")
        self.assertEqual(flat["apply_url"], "https://example.com/j1")

    def test_a_migrated_date_is_marked_approximate(self):
        """`submitted_at` for pre-column rows is the migration's guess at the date.

        Printing it as a plain timestamp would turn a guess into a fact in the one
        artifact that leaves the app.
        """
        flat = excel.flatten_application(app_row(submitted_at_estimated=1))
        self.assertEqual(flat["submitted"], "2026-11-20 18:04 (approx.)")

    def test_an_internal_engine_name_is_labelled(self):
        self.assertEqual(excel.flatten_application(app_row(engine="claude-chrome"))["engine"], "Claude (Chrome)")

    def test_a_never_submitted_application_still_exports(self):
        flat = excel.flatten_application(app_row(status="queued", submitted_at=None))
        self.assertEqual((flat["submitted"], flat["status"]), ("", "queued"))


class CsvTests(unittest.TestCase):
    def test_header_and_one_row_per_application(self):
        text = excel.applications_csv([app_row("a"), app_row("b", status="rejected")])
        lines = text.strip().splitlines()
        self.assertEqual(lines[0].split(",")[:3], ["Submitted", "Status", "Company"])
        self.assertEqual(len(lines), 3)
        self.assertIn("rejected", lines[2])

    def test_no_none_leaks_into_a_cell(self):
        text = excel.applications_csv([app_row(note=None, summary=None, attempts=None)])
        self.assertNotIn("None", text)


class TimelineTests(unittest.TestCase):
    EVENTS = [{"to_status": "submitted", "at": "2026-11-20T18:04:11+00:00", "source": "you", "from_status": None, "note": None},
              {"to_status": "oa", "at": "2026-11-28T09:00:00+00:00", "source": "you", "from_status": "submitted", "note": None},
              {"to_status": "rejected", "at": "2026-12-02T07:22:48+00:00", "source": "you", "from_status": "oa",
               "note": "Rejection email received."}]

    def test_the_whole_pipeline_fits_in_one_cell(self):
        self.assertEqual(excel.timeline(self.EVENTS),
                         "submitted 2026-11-20 > online assessment 2026-11-28 > rejected 2026-12-02")

    def test_a_reconstructed_stage_is_marked(self):
        """A backfilled row was derived from two columns, not observed."""
        self.assertIn("?", excel.timeline([{**self.EVENTS[0], "source": "backfill"}]))

    def test_no_history_is_an_empty_cell_not_a_crash(self):
        self.assertEqual(excel.timeline([]), "")
        self.assertEqual(excel.flatten_application(app_row())["timeline"], "")


class WorkbookTests(unittest.TestCase):
    def test_one_sheet_for_everything_plus_one_per_status(self):
        wb = excel.applications_workbook([app_row("a"), app_row("b", status="rejected"),
                                          app_row("c", status="rejected")])
        self.assertEqual(wb.sheetnames, ["all", "timeline", "rejected", "submitted"])
        self.assertEqual(wb["all"].max_row, 4)
        self.assertEqual(wb["rejected"].max_row, 3)
        self.assertEqual(wb["all"].freeze_panes, "A2")

    def test_the_timeline_sheet_has_a_row_per_status_change_newest_first(self):
        wb = excel.applications_workbook([app_row("a", events=TimelineTests.EVENTS)])
        ws = wb["timeline"]
        self.assertEqual(ws.max_row, 4)
        self.assertEqual([c.value for c in ws[2]][3:5], ["online assessment", "rejected"])
        self.assertEqual([c.value for c in ws[4]][4], "submitted")


class ExportRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = Store(self.root / "jobs.db")
        self.patches = [patch.object(profile, "load_profile", return_value={"name": "Alex Example"}),
                        patch.object(profile, "load_answers", return_value=[]),
                        patch.object(profile, "resume_path", return_value=None),
                        patch.object(profile, "COVER_LETTER_DIR", self.root / "cover_letter")]
        for p in self.patches:
            p.start()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.store, self.root / "search.json"))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        for p in reversed(self.patches):
            p.stop()
        self.store.close()
        self.tmp.cleanup()

    def add(self, job_id, filter_reason=None, status="submitted"):
        job = Job.from_hit({"objectID": job_id})
        job.title, job.company, job.via = "Software Engineer", "Example", "greenhouse"
        self.store.upsert_many([job], "test",
                               rejection_reasons={job_id: filter_reason} if filter_reason else None)
        self.store.queue_application(job_id)
        self.store.update_application(job_id, status=status)

    def get(self, path):
        with urllib.request.urlopen(self.base + path) as r:
            return r.read(), dict(r.headers)

    def test_csv_download_carries_a_filename_and_a_bom(self):
        self.add("a")
        body, headers = self.get("/api/applications/export?format=csv")
        self.assertIn("text/csv", headers["Content-Type"])
        self.assertIn("attachment; filename=\"applications-all-", headers["Content-Disposition"])
        # Excel reads a plain UTF-8 CSV as Latin-1; the BOM is what stops it.
        self.assertTrue(body.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"Software Engineer", body)

    def test_xlsx_download_is_a_real_workbook(self):
        self.add("a")
        body, headers = self.get("/api/applications/export?format=xlsx")
        self.assertIn("spreadsheetml", headers["Content-Type"])
        import io
        wb = openpyxl.load_workbook(io.BytesIO(body))
        self.assertEqual(wb["all"].max_row, 2)

    def test_status_narrows_the_export(self):
        self.add("a", status="submitted")
        self.add("b", status="rejected")
        body, _ = self.get("/api/applications/export?format=csv&status=submitted")
        self.assertEqual(len(body.decode("utf-8-sig").strip().splitlines()), 2)

    def test_imported_history_is_in_the_ledger_even_though_the_jobs_tab_hides_it(self):
        """The hidden rows are the point of the export, not an accident to filter out.

        The 180-odd applications imported from the old dashboard carry a
        `filter_reason`, which is what keeps them out of the Jobs list and out of
        the daily jobs Excel. The ledger is the one place they must appear.
        """
        self.add("imported", filter_reason=IMPORTED_HISTORY_REASON)
        row = next(r for r in json.loads(self.get("/api/jobs")[0]) if r["id"] == "imported")
        self.assertEqual(row["filter_reason"], IMPORTED_HISTORY_REASON)   # hidden in the Jobs list
        body, _ = self.get("/api/applications/export?format=csv")
        self.assertIn("imported", body.decode("utf-8-sig"))


if __name__ == "__main__":
    unittest.main()

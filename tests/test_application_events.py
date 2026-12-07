"""The status timeline.

`applications` keeps one status per job, overwritten in place, so until the event
log existed the ledger could say "rejected, updated Dec 2" and nothing more: the
day it was sent and the day it died were the same column. These tests pin the two
things that make the log worth having -- that every real move is recorded once,
and that a note or a repeated write is not a move.
"""
import tempfile
import unittest
from pathlib import Path

from jobFilter.models import Job
from jobFilter.store import OUTCOME_STATUSES, SUBMITTED_STATUSES, Store


def add_job(store, job_id="j1", title="Software Engineer", company="VAST Data"):
    job = Job.from_hit({"objectID": job_id})
    job.title, job.company, job.via, job.apply_url = title, company, "greenhouse", f"https://example.com/{job_id}"
    store.upsert_many([job], "test")


class EventLogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "jobs.db")
        add_job(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def moves(self, job_id="j1"):
        return [(e["from_status"], e["to_status"]) for e in self.store.application_events(job_id)]

    def test_the_pipeline_is_recorded_stage_by_stage(self):
        self.store.mark_submitted("j1")
        for status in ("oa", "interview", "offer"):
            self.store.update_application("j1", status=status)
        self.assertEqual(self.moves(), [(None, "submitted"), ("submitted", "oa"),
                                        ("oa", "interview"), ("interview", "offer")])

    def test_a_note_without_a_status_change_is_not_an_event(self):
        """Otherwise fixing a typo in a note buries the three changes that matter."""
        self.store.mark_submitted("j1")
        self.store.update_application("j1", note="followed up by email")
        self.store.update_application("j1", status="submitted", note="again")
        self.assertEqual(self.moves(), [(None, "submitted")])

    def test_the_note_of_the_change_is_kept_with_it(self):
        self.store.mark_submitted("j1")
        self.store.update_application("j1", status="rejected", note="Rejection email received.")
        self.assertEqual(self.store.application_events("j1")[-1]["note"], "Rejection email received.")

    def test_who_moved_it_is_recorded(self):
        self.store.queue_application("j1")
        self.store.update_application("j1", source="engine", status="failed")
        self.store.update_application("j1", status="skipped")
        self.assertEqual([e["source"] for e in self.store.application_events("j1")], ["you", "engine", "you"])

    def test_an_outcome_never_rewrites_the_submission_date(self):
        """The ledger is ordered by submission date; a rejection is not a re-send."""
        self.store.mark_submitted("j1")
        sent = self.store.get_application("j1")["submitted_at"]
        for status in OUTCOME_STATUSES[1:]:
            self.store.update_application("j1", status=status)
            self.assertEqual(self.store.get_application("j1")["submitted_at"], sent, status)

    def test_an_outcome_on_a_row_that_never_had_a_submission_date_gets_one(self):
        """Nine imported records carry no date at all; a rejection must not sort them
        in with the queue, where `submitted_at IS NULL` puts them."""
        self.store.queue_application("j1")
        self.store.update_application("j1", status="failed")
        self.store.update_application("j1", status="rejected")
        app = self.store.get_application("j1")
        self.assertTrue(app["submitted_at"])
        self.assertEqual(app["submitted_at_estimated"], 1)

    def test_deleting_an_application_takes_its_history_with_it(self):
        self.store.mark_submitted("j1")
        self.store.delete_application("j1")
        self.assertEqual(self.store.application_events("j1"), [])

    def test_one_query_for_every_timeline(self):
        add_job(self.store, "j2")
        self.store.mark_submitted("j1")
        self.store.mark_submitted("j2")
        self.store.update_application("j2", status="interview")
        every = self.store.application_event_map()
        self.assertEqual(len(every["j1"]), 1)
        self.assertEqual([e["to_status"] for e in every["j2"]], ["submitted", "interview"])
        self.assertEqual(list(self.store.application_event_map(["j2"])), ["j2"])
        self.assertEqual(self.store.application_event_map([]), {})

    def test_the_new_stages_are_valid_statuses_that_count_as_submitted(self):
        for status in ("oa", "interview", "offer"):
            self.assertIn(status, SUBMITTED_STATUSES)
            self.store.update_application("j1", status=status)   # no ValueError
        with self.assertRaises(ValueError):
            self.store.update_application("j1", status="ghosted")


class BackfillTests(unittest.TestCase):
    """Reopening a database written before the event log existed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "jobs.db"
        store = Store(self.path)
        add_job(store, "sent")
        add_job(store, "dead")
        add_job(store, "dateless")
        store.mark_submitted("sent")
        store.mark_submitted("dead")
        store.update_application("dead", status="rejected")
        store.conn.execute("INSERT INTO applications (job_id, status, engine, created_at, updated_at) "
                           "VALUES ('dateless', 'rejected', 'manual', '', '')")
        store.conn.execute("DELETE FROM application_events")
        store.conn.commit()
        store.close()
        self.store = Store(self.path)          # the migration runs here

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_a_submitted_record_gets_its_submission_day_back(self):
        events = self.store.application_events("sent")
        self.assertEqual([(e["to_status"], e["source"]) for e in events], [("submitted", "backfill")])
        self.assertEqual(events[0]["at"], self.store.get_application("sent")["submitted_at"])

    def test_a_rejection_is_reconstructed_as_two_stages(self):
        self.assertEqual([e["to_status"] for e in self.store.application_events("dead")],
                         ["submitted", "rejected"])

    def test_a_record_with_no_date_at_all_gets_no_invented_one(self):
        """An event dated "now" would claim a day it was rejected. Empty is honest."""
        self.assertEqual(self.store.application_events("dateless"), [])

    def test_reopening_again_does_not_duplicate_the_backfill(self):
        again = Store(self.path)
        self.addCleanup(again.close)
        self.assertEqual(len(again.application_events("dead")), 2)


if __name__ == "__main__":
    unittest.main()

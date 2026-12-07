"""The free pre-screen and the company rule that feeds it.

Both exist because of one real posting: RTX's "Full Stack Software Engineer I
(Onsite)", found 2026-11-30, whose description says "U.S. citizenship is
required" while its ApplyGuy feed entry carries no clearance field at all. The
metadata rule could not see it and the paid screening was switched off, so it
reached the jobs list. The sentences below are taken from that posting and
from the other two of the same batch (RTX Tucson, GDIT).
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jobFilter.filters import apply_rules
from jobFilter import prescreen
from jobFilter.sources import _job
from jobFilter.store import Store

ROOT = Path(__file__).resolve().parent.parent


class RestrictionTests(unittest.TestCase):
    def test_catches_the_postings_that_reached_the_list(self):
        for text in [
            # RTX, verbatim (including the zero-width space its Workday page carries)
            "The ability to obtain and maintain a U.S. government issued security clearance is required.​ "
            "U.S. citizenship is required, as only U.S. citizens are eligible for a security clearance",
            "US Citizenship Required:",                       # GDIT
            "Must be a U.S. Citizen.",
            "This role requires US citizenship.",
            "This position is open only to U.S. citizens.",
            "Applicants must be a U.S. citizen or lawful permanent resident.",
            "US Citizens or Green Card holders only.",
            "An active Secret clearance is required.",
            "Candidates must possess a TS/SCI clearance with polygraph.",
            "Applicants must be able to obtain and maintain a DoD security clearance.",
            "Due to ITAR requirements, applicants must be a U.S. person.",
            "This position is export controlled and requires U.S. person status.",
        ]:
            self.assertIsNotNone(prescreen.restriction(text), text)

    def test_stays_quiet_on_boilerplate_that_merely_mentions_citizenship(self):
        """A false reject here costs an application and no model ever reviews it,
        so silence is the safe failure: these all have to come back None."""
        for text in [
            "We are an equal opportunity employer and consider all applicants without regard to citizenship status.",
            "US citizens, green card holders and those authorized to work in the US are encouraged to apply; we sponsor H-1B.",
            "You will work with teams across the U.S. and Europe.",
            "This is a U.S.-based remote role.",
            "Experience with export compliance software is a plus.",
            "Clearance is not required for this position.",
            "We welcome applicants of any citizenship.",
            "",
        ]:
            self.assertIsNone(prescreen.restriction(text), text)

    def test_a_us_abbreviation_does_not_end_the_sentence(self):
        """'U.S.' ends in a period; splitting on it cut every citizenship phrase in half."""
        self.assertEqual(prescreen.sentences("Must be a U.S. citizen. Apply today."),
                         ["Must be a U.S. citizen.", "Apply today."])


class PrescreenJobTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "jobs.db")
        self.job = _job("applyguy", id="j1", dedup_key="j1", title="Full Stack Software Engineer I",
                        company="RTX", apply_url="https://example.com/jobs/j1",
                        countries=["US"], category="Software Development")
        self.store.upsert_many([self.job], "run-1")
        self.row = self.store.get("j1")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def prescreen_with(self, description, rules=None):
        with patch.object(prescreen, "fetch_description", return_value=description):
            return prescreen.prescreen_job(self.store, self.row, rules=rules)

    def test_a_stated_citizenship_bar_is_stored_as_a_free_rejection(self):
        result = self.prescreen_with("Great team. U.S. citizenship is required for this role. Apply now.")
        self.assertEqual(result["outcome"], "blocked")
        saved = self.store.get("j1")["screening"]
        self.assertEqual(saved["verdict"], "unlikely")
        self.assertTrue(saved["requires_citizenship"])
        self.assertEqual(saved["model"], "phrase-rule")
        self.assertEqual(saved["cost_usd"], 0.0)
        self.assertIn("citizenship is required", saved["evidence"][0])
        self.assertEqual(self.store.get("j1")["review"]["state"], "not_suitable")

    def test_a_stated_sponsorship_refusal_is_also_caught(self):
        result = self.prescreen_with("We are unable to offer visa sponsorship for this role.")
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(self.store.get("j1")["screening"]["statement"], "no_sponsorship")

    def test_a_clean_posting_stores_nothing_and_stays_unscreened(self):
        """A miss means 'not decided'. Storing it would hide the job from the
        paid screening, which is the only step that can check H-1B history."""
        result = self.prescreen_with("We build payments infrastructure. New grads welcome.")
        self.assertEqual(result["outcome"], "clear")
        self.assertIsNone(self.store.get("j1")["screening"])
        self.assertEqual([r["id"] for r in self.store.unscreened()], ["j1"])

    def test_an_unreadable_posting_is_reported_not_rejected(self):
        self.assertEqual(self.prescreen_with("")["outcome"], "no_description")
        self.assertIsNone(self.store.get("j1")["screening"])

    def test_a_stated_experience_minimum_above_the_limit_is_rejected(self):
        """The reported bug: Greenhouse and Ashby carry no experience field at
        all, so a posting stating '5+ years' passed every rule, then just
        scored zero on the level part instead of being marked Not suitable."""
        result = self.prescreen_with(
            "We are looking for a software engineer with 5+ years of professional experience.",
            rules={"max_min_yoe": 1})
        self.assertEqual(result["outcome"], "blocked")
        self.assertEqual(result["tag"], "5+ years required")
        saved = self.store.get("j1")["screening"]
        self.assertEqual(saved["new_grad_fit"], False)
        self.assertIsNone(saved["verdict"], "sponsorship was never addressed; only seniority was")
        self.assertEqual(saved["model"], "phrase-rule")
        self.assertEqual(saved["cost_usd"], 0.0)
        self.assertIn("5+ years", saved["evidence"][0])
        self.assertEqual(self.store.get("j1")["review"]["state"], "not_suitable")
        self.assertIn("Not a new-grad role", self.store.get("j1")["review"]["reasons"])

    def test_the_rejection_also_counts_as_screened_so_no_money_is_spent_on_it(self):
        self.prescreen_with("Requires a minimum of 6 years of experience.", rules={"max_min_yoe": 1})
        self.assertEqual(self.store.unscreened(), [])

    def test_without_a_configured_limit_the_check_is_skipped(self):
        """No rules passed (e.g. --no-rules, or the existing tests above): same
        behavior as before this check existed."""
        result = self.prescreen_with("Requires 10+ years of experience. Nothing else stated.")
        self.assertEqual(result["outcome"], "clear")

    def test_experience_within_the_limit_is_not_a_rejection(self):
        result = self.prescreen_with(
            "New grads welcome. 0-1 years of experience is fine.", rules={"max_min_yoe": 1})
        self.assertEqual(result["outcome"], "clear")

    def test_a_citizenship_bar_is_reported_as_that_not_as_experience(self):
        """Both could independently be true; the sentence actually matched is
        the one stored, in the order citizenship/clearance, refusal, experience."""
        result = self.prescreen_with(
            "Must be a U.S. citizen. Also requires 6+ years of experience.", rules={"max_min_yoe": 1})
        self.assertEqual(result["tag"], "citizenship")

    def test_batch_counts_each_outcome_and_survives_a_dead_link(self):
        rows = [self.row, self.row, self.row]
        texts = iter(["U.S. citizenship is required.", "Nothing to see here.", ""])
        with patch.object(prescreen, "fetch_description", side_effect=lambda row: next(texts)):
            result = prescreen.prescreen_batch(self.store, rows, concurrency=1)
        self.assertEqual(result["counts"], {"blocked": 1, "clear": 1, "no_description": 1, "failed": 0})
        with patch.object(prescreen, "fetch_description", side_effect=RuntimeError("404")):
            failed = prescreen.prescreen_batch(self.store, [self.row], concurrency=1)
        self.assertEqual(failed["counts"]["failed"], 1)


class PrescreenConcurrencyTests(unittest.TestCase):
    """2026-12-06: "Pre-screen failed: database is locked". Every row opened a
    fresh Store, and each open wrote (migrations), so 8 workers plus the
    server's own connection outran sqlite's 5s lock wait and the whole batch died."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "jobs.db")
        jobs = [_job("applyguy", id=f"j{i}", dedup_key=f"j{i}", title="Software Engineer I",
                     company=f"Co{i}", apply_url=f"https://example.com/jobs/{i}",
                     countries=["US"], category="Software Development") for i in range(60)]
        self.store.upsert_many(jobs, "run-1")
        self.rows = [self.store.get(f"j{i}") for i in range(60)]

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_eight_workers_finish_every_row_while_the_server_connection_reads(self):
        opens = []
        real_init = Store.__init__

        def counting_init(store_self, path, migrate=True):
            opens.append(migrate)
            real_init(store_self, path, migrate=migrate)

        with patch.object(Store, "__init__", counting_init), \
             patch.object(prescreen, "fetch_description", return_value="U.S. citizenship is required."):
            result = prescreen.prescreen_batch(self.store, self.rows, concurrency=8)
        self.assertEqual(result["counts"], {"blocked": 60, "clear": 0, "no_description": 0, "failed": 0})
        self.assertLessEqual(len(opens), 8, "one connection per worker thread, not one per row")
        self.assertNotIn(True, opens, "workers must not rerun the migrations")
        self.assertEqual(self.store.conn.execute("SELECT COUNT(*) FROM screenings").fetchone()[0], 60)
        self.assertEqual(self.store.conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_a_connection_that_cannot_open_fails_its_rows_not_the_batch(self):
        with patch.object(prescreen, "Store", side_effect=RuntimeError("database is locked")):
            result = prescreen.prescreen_batch(self.store, self.rows[:3], concurrency=1)
        self.assertEqual(result["counts"]["failed"], 3)


class ExcludeCompaniesTests(unittest.TestCase):
    def rules(self):
        cfg = json.loads((ROOT / "setup" / "search.json").read_text())
        return {k: v for k, v in cfg["rules"].items() if not k.startswith("_")}

    def split(self, *companies):
        jobs = [_job("applyguy", id=c, dedup_key=c, title="Software Engineer", company=c,
                     countries=["US"], category="Software Development",
                     apply_url="https://example.com") for c in companies]
        kept, rejected = apply_rules(jobs, self.rules())
        return [j.company for j in kept], {j.company: r for j, r in rejected}

    def test_the_defense_contractors_that_slipped_through_are_dropped_by_name(self):
        kept, rejected = self.split("RTX", "GDIT", "Lockheed Martin", "Leidos", "Northrop Grumman")
        self.assertEqual(kept, [])
        self.assertTrue(all(r.startswith("company ") for r in rejected.values()), rejected)

    def test_short_names_do_not_swallow_unrelated_employers(self):
        """'saic' as a substring rejected Saicon Consultants, so these entries
        are spelled 'word:saic' and friends."""
        kept, _ = self.split("Saicon Consultants", "Mitrex", "Stripe", "Datadog")
        self.assertEqual(kept, ["Saicon Consultants", "Mitrex", "Stripe", "Datadog"])


if __name__ == "__main__":
    unittest.main()


class IncrementalScopeTests(unittest.TestCase):
    """The pre-screen now runs automatically after every scan, so the set it
    works on has to shrink. A clear pre-screen deliberately stores no screening
    row (a miss means "not decided", not "fine"), so `unscreened` alone would
    hand back every already-read posting on every scan, forever."""

    def setUp(self):
        import tempfile, pathlib
        from jobFilter.store import Store
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.store = Store(pathlib.Path(self.dir.name) / "jobs.db")
        self.addCleanup(self.store.close)
        self.store.upsert_many([_job("applyguy", id=i, dedup_key=i, title="Software Engineer",
                             company=i, apply_url=f"https://example.com/{i}")
                        for i in ("a", "b")], "run-1")

    def test_a_posting_already_read_is_not_read_again(self):
        self.assertEqual(len(self.store.unscreened(limit=10, unread_only=True)), 2)
        self.store.save_description("a", "We are hiring. Nothing here bars an F-1 candidate.")
        left = self.store.unscreened(limit=10, unread_only=True)
        self.assertEqual([r["id"] for r in left], ["b"])

    def test_the_paid_screening_still_sees_it(self):
        """Reading a posting is not a verdict on it: only a web search can tell
        whether the employer has ever filed an H-1B."""
        self.store.save_description("a", "We are hiring.")
        self.assertEqual({r["id"] for r in self.store.unscreened(limit=10)}, {"a", "b"})


class ExperienceTierTests(unittest.TestCase):
    """The two tiers, at the point the posting body is read."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "jobs.db")
        self.addCleanup(self.store.close)
        self.rules = {"max_min_yoe": 1, "max_min_yoe_titled_new_grad": 3}

    def outcome(self, title, description):
        job = _job("greenhouse", id=title, dedup_key=title, title=title, company="Example",
                   apply_url="https://example.com/j", countries=["US"], category="Software Development")
        self.store.upsert_many([job], "run-1")
        with patch.object(prescreen, "fetch_description", return_value=description):
            return prescreen.prescreen_job(self.store, self.store.get(title), rules=self.rules)["outcome"]

    def test_a_new_grad_title_may_state_a_small_minimum(self):
        """NVIDIA's "Deep Learning Software Engineer ... New College Grad 2027"
        asks for 2+ years. She wants to see it."""
        self.assertEqual(self.outcome(
            "Deep Learning Software Engineer - New College Grad 2027",
            "You will optimise inference. 2+ years of experience with CUDA."), "clear")

    def test_the_same_sentence_under_an_ordinary_title_is_still_a_rejection(self):
        self.assertEqual(self.outcome(
            "Software Engineer",
            "You will optimise inference. 2+ years of experience with CUDA."), "blocked")

    def test_a_new_grad_title_does_not_excuse_any_number_at_all(self):
        self.assertEqual(self.outcome(
            "Electrical Component Engineer I (Onsite)",
            "Requires a minimum of 5 years of experience."), "blocked")

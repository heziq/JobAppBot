"""The two local scores: can she get it (eligible), and is it for her (match).

They are separate because they fail differently. The ranking exists because the board
registry made the list too long to read in found order, and it must push down the two
kinds of noise registry scale produces — other engineering disciplines that match a
bare "engineer", and senior roles — without ever rejecting on a guess: a posting that
really states a bar is dropped by the rules or the free pre-screen, long before here.
"""
import unittest

from jobFilter import scoring

VOCAB = {"sde": ["golang", "postgres", "kubernetes", "distributed systems", "grpc", "terraform"],
         "mle": ["pytorch", "transformers", "cuda", "fine-tuning", "inference latency", "rag"]}


def row(title, **job):
    base = {"title": title, "company": "Example", "min_yoe": None, "published_millis": None,
            "visa_sponsorship": None, "technical_tools": [], "requirements_summary": None}
    base.update(job)
    return {"id": "j1", "job": base}


class MatchRoleTests(unittest.TestCase):
    def points(self, title):
        return scoring.match(row(title), vocabularies={})["parts"]["role"]["points"]

    def test_the_titles_she_searches_for_score_full(self):
        for title in ["Software Engineer, New Grad", "Backend Developer", "ML Engineer",
                      "SDE I", "LLM Engineer", "Member of Technical Staff", "AI Engineer",
                      "Forward Deployed Engineer", "Software Development Engineer I",
                      "AI/ML Engineer", "Full Stack Engineer - University Grad"]:
            self.assertEqual(self.points(title), 40, title)

    def test_an_adjacent_technical_role_scores_below_a_core_one(self):
        """Keep them in the list, but never tied with a software or AI engineer title.

        An SRE or data-platform posting is full of the same Kubernetes and Python
        vocabulary her resume has, so the stack half of the match score cannot tell
        them apart. If the role half calls them equal too, the ranking cannot either.
        """
        for title in ["Data Scientist I", "Research Engineer", "Site Reliability Engineer",
                      "Data Engineer", "Security Engineer", "Quantitative Researcher",
                      "Applied Scientist", "Platform Engineer"]:
            self.assertEqual(self.points(title), 30, title)
        self.assertGreater(self.points("Software Engineer I"), self.points("Data Engineer I"))

    def test_seniority_is_not_this_score_s_job(self):
        """A senior title stays a core role here and is zeroed by the level score.

        Scoring it down twice would make "Senior Software Engineer" rank below an
        unrelated discipline, which is not what it is -- and the reason given in the
        UI would say the wrong thing.
        """
        self.assertEqual(self.points("Senior Software Engineer"), 40)
        level = scoring.eligibility(row("Senior Software Engineer"))["parts"]["level"]
        self.assertEqual(level["points"], 0)

    def test_the_other_disciplines_a_bare_engineer_rule_lets_in_score_zero(self):
        """Real titles from a 300-board registry sample."""
        for title in ["Manufacturing Engineer - Summer Internship 2027", "Mechanical Engineer II",
                      "Water/Wastewater Engineer, Early Career", "Field Service Engineer", "Sales Engineer"]:
            self.assertEqual(self.points(title), 0, title)

    def test_an_unqualified_engineer_lands_in_between(self):
        self.assertEqual(self.points("Engineer I"), 14)


class MatchResumeTests(unittest.TestCase):
    def test_the_better_resume_wins_and_is_named(self):
        ml = scoring.match(row("Engineer"), vocabularies=VOCAB,
                           description="You will train and serve models in PyTorch with CUDA, "
                                       "run fine-tuning jobs, cut inference latency and build RAG pipelines. "
                                       "Transformers everywhere.")
        self.assertEqual(ml["resume"], "mle")
        self.assertGreater(ml["per_resume"]["mle"], ml["per_resume"]["sde"])
        self.assertIn("MLE", ml["resume_why"])

        backend = scoring.match(row("Engineer"), vocabularies=VOCAB,
                                description="Go and Golang services on Kubernetes, Postgres at scale, "
                                            "gRPC between distributed systems, Terraform for everything.")
        self.assertEqual(backend["resume"], "sde")

    def test_a_posting_nobody_has_read_cannot_earn_the_full_stack_points(self):
        unread = scoring.match(row("Software Engineer"), vocabularies=VOCAB)
        self.assertLessEqual(unread["parts"]["stack"]["points"], 18)
        self.assertIn("not read yet", unread["parts"]["stack"]["why"])


class EligibilityTests(unittest.TestCase):
    def parts(self, r, **kw):
        return scoring.eligibility(r, **kw)["parts"]

    def test_screening_beats_the_source_flag(self):
        r = row("Software Engineer", visa_sponsorship=True)
        r["screening"] = {"status": "ok", "verdict": "unlikely"}
        self.assertEqual(self.parts(r)["visa"]["points"], 0)

    def test_a_citizenship_requirement_zeroes_the_visa_part(self):
        r = row("Software Engineer")
        r["screening"] = {"status": "ok", "verdict": "likely", "requires_citizenship": True}
        self.assertEqual(self.parts(r)["visa"]["points"], 0)

    def test_silence_about_sponsorship_sits_in_the_middle(self):
        """Most postings say nothing. That is not evidence against sponsorship, and
        scoring it as such would bury everything nobody has screened yet."""
        points = self.parts(row("Software Engineer"))["visa"]["points"]
        self.assertGreater(points, 0)
        self.assertLess(points, 45)

    def test_company_history_is_used_when_nothing_else_is_known(self):
        self.assertEqual(self.parts(row("Software Engineer"), company_verdict="likely")["visa"]["points"], 36)

    def test_senior_titles_and_stated_experience_lose_the_level_part(self):
        self.assertEqual(self.parts(row("Senior Software Engineer"))["level"]["points"], 0)
        self.assertEqual(self.parts(row("Staff+ Software Engineer"))["level"]["points"], 0)
        self.assertEqual(self.parts(row("Software Engineer", min_yoe=5))["level"]["points"], 0)

    def test_new_grad_titles_score_full_including_technical_staff(self):
        self.assertEqual(self.parts(row("Software Engineer I"))["level"]["points"], 30)
        self.assertEqual(self.parts(row("Associate Software Developer"))["level"]["points"], 30)
        self.assertGreater(self.parts(row("Member of Technical Staff"))["level"]["points"], 0)

    def test_experience_stated_only_in_the_body_still_counts(self):
        """The search rules never see this: Greenhouse and Ashby carry no experience field."""
        parts = self.parts(row("Software Engineer"),
                           description="We are looking for someone with 6 years of experience in Go.")
        self.assertEqual(parts["level"]["points"], 0)

    def test_requirements_only_the_body_states(self):
        self.assertEqual(self.parts(row("Research Engineer"),
                                    description="A PhD in machine learning is required.")["requirements"]["points"], 0)
        self.assertEqual(self.parts(row("Software Engineer Intern"),
                                    description="You must be currently enrolled and returning to school "
                                                "after the internship.")["requirements"]["points"], 0)
        self.assertEqual(self.parts(row("Software Engineer"),
                                    description="Bachelor's degree or equivalent experience.")["requirements"]["points"], 25)

    def test_an_unread_posting_is_uncertain_not_disqualified(self):
        points = self.parts(row("Software Engineer"))["requirements"]["points"]
        self.assertGreater(points, 0)
        self.assertLess(points, 25)


class CombinedTests(unittest.TestCase):
    def test_both_scores_are_reported_separately(self):
        explained = scoring.explain(row("Software Engineer, New Grad"), vocabularies=VOCAB)
        self.assertIn("eligible", explained)
        self.assertIn("match", explained)
        self.assertLessEqual(explained["eligible"], 100)
        self.assertLessEqual(explained["match"], 100)
        self.assertLessEqual(explained["score"], 100)

    def test_a_new_grad_software_role_outranks_a_senior_one_and_a_mechanical_one(self):
        good = scoring.score(row("Software Engineer, New Grad"), vocabularies=VOCAB)
        senior = scoring.score(row("Senior Software Engineer"), vocabularies=VOCAB)
        mech = scoring.score(row("Mechanical Engineer - Early Career"), vocabularies=VOCAB)
        self.assertGreater(good, senior)
        self.assertGreater(good, mech)

    def test_a_rejected_or_applied_job_cannot_sit_at_the_top(self):
        r = row("Software Engineer, New Grad")
        r["review"] = {"state": "not_suitable"}
        self.assertLessEqual(scoring.score(r, vocabularies=VOCAB), 20)
        applied = row("Software Engineer, New Grad")
        applied["app_status"] = "submitted"
        self.assertLessEqual(scoring.score(applied, vocabularies=VOCAB), 20)

    def test_every_part_is_explained(self):
        explained = scoring.explain(row("Software Engineer, New Grad"), vocabularies=VOCAB)
        self.assertEqual(set(explained["eligible_parts"]), {"visa", "level", "requirements"})
        self.assertEqual(set(explained["match_parts"]), {"role", "stack"})
        self.assertTrue(all(p["why"] for p in explained["parts"].values()))


class BodyStorageTests(unittest.TestCase):
    def test_a_posting_round_trips_and_gets_smaller(self):
        text = "We are hiring a software engineer. " * 300
        packed = scoring.pack(text)
        self.assertLess(len(packed), len(text) / 3)
        self.assertEqual(scoring.unpack(packed), text)

    def test_unreadable_storage_is_empty_not_an_error(self):
        self.assertEqual(scoring.unpack(b"not zlib"), "")
        self.assertEqual(scoring.unpack(None), "")


if __name__ == "__main__":
    unittest.main()


class EarlyCareerTitleTests(unittest.TestCase):
    """Whether a stated experience minimum disqualifies depends on the title.

    Real postings, all found in this install: employers title a role for new
    graduates and still write a floor that internships and coursework satisfy.
    The same number on a title that never mentions new graduates means what it
    says.
    """

    def test_titles_that_say_the_role_is_for_someone_starting_out(self):
        for title in [
            "Deep Learning Software Engineer, Inference and Model Optimization - New College Grad 2027",
            "Associate Forward Deployed Engineer - Delivery",
            "Software Engineer Intern (AI / ML) - Summer 2027",
            "Junior Platform Engineer",
            "Software Engineer I",
            "Associate Software Engineer, Early Career",
            "New Grad - Engineering (full-time)",
        ]:
            self.assertTrue(scoring.titled_early_career(title), title)

    def test_a_level_numeral_does_not_cancel_an_explicit_new_grad_phrase(self):
        """A real posting: the numeral and the phrase disagree, and the phrase
        is the more deliberate of the two."""
        self.assertTrue(scoring.titled_early_career("Software Engineer II New College Grad - Master's"))

    def test_a_seniority_word_does_cancel_it(self):
        for title in ["Senior Software Engineer, University Programs",
                      "Staff Software Engineer", "Engineering Manager, New Grad Program",
                      "Principal Engineer I"]:
            self.assertFalse(scoring.titled_early_career(title), title)

    def test_an_ordinary_title_claims_nothing(self):
        for title in ["Software Engineer", "Backend Developer", "Forward Deployed Engineer"]:
            self.assertFalse(scoring.titled_early_career(title), title)

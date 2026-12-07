"""The 2026-12-04 tightening: refusal wordings, citizenship/clearance wordings,
seniority and discipline title rules, resume technology coverage, location bonus.
Every positive case is a sentence or title that reached this install's list."""
import unittest
from types import SimpleNamespace

from jobFilter.descriptions import stated_refusal
from jobFilter.filters import _discipline, _seniority
from jobFilter.prescreen import restriction
from jobFilter import scoring


class RefusalWordingsTests(unittest.TestCase):
    def test_padded_wordings_the_phrase_list_missed(self):
        for text in [
            "This position is ineligible for employment Visa sponsorship.",
            "IBM will not be providing visa sponsorship for this position now or in the future.",
            "Note: Fidelity will not provide immigration sponsorship for this position",
            "Applicants must be legally authorized to work in the United States without the need for current or future employment-based visa sponsorship.",
            "URBAN SCIENCE DOES NOT AND WILL NOT PROVIDE IMMIGRATION RELATED SPONSORSHIP FOR THIS ROLE, NOW OR IN THE FUTURE.",
            "Please note that work sponsorship for this position may not be available now or in the future.",
            "Individuals with temporary visas such as E, F-1(including those with OPT or CPT) , H-1, H-2, L-1, B, J or TN, or who need sponsorship for work authorization now or in the future, are not eligible for hire.",
            "Candidates must already have work authorization that would permit them to work for ABB in the US permanently.",
            "This position requires permanent work authorization in the United States.",
            "Employment visa sponsorship is unavailable for this position.",
            "Toyota does not offer support or sponsorship of job applicants for employment-based visas or any other work authorization for this role now or in the future.",
        ]:
            self.assertIsNotNone(stated_refusal(text), text)

    def test_offers_questions_and_boilerplate_stay_quiet(self):
        for text in [
            "We do sponsor visas! However, we aren't able to successfully sponsor visas for every role and every candidate.",
            "Do you now or in the future require employment visa sponsorship to continue working in the United States?*",
            "Will you now or in the future require employer sponsorship for employment visa status (such as an H-1B or O-1)?",
            "Must be legally authorized to work in the U.S. F-1 OPT is supported.",
            "Limited immigration sponsorship may be available.",
            "The source does not specify a base salary range or visa sponsorship policy.",
            "Each group has an executive sponsor and is open to all employees.",
            "Employer-sponsored 401(k) plan.",
            "We do sponsor and take over sponsorship of employment visas for this role.",
        ]:
            self.assertIsNone(stated_refusal(text), text)


class RestrictionWordingsTests(unittest.TestCase):
    def test_new_citizenship_clearance_and_designated_country_wordings(self):
        for text, tag in [
            ("As required by a federal contract or subcontract, only U.S. citizens will be hired for this position.", "citizenship"),
            ("- Must US Citizen or US National", "citizenship"),
            ("To be considered, you must also be a U.S. Citizen", "citizenship"),
            ("- Be a US Citizen with no dual citizenship", "citizenship"),
            ("Successful applicants must provide proof of U.S. citizenship, which is required to comply with federal regulations.", "citizenship"),
            ("- Active TS/SCI with Polygraph level of security clearance.", "security clearance"),
            ("TS Clearance with Customer Appropriate Polygraph", "security clearance"),
            ("JPL will not accept applications from citizens of designated countries unless they are U.S. Citizens.", "ITAR / export control"),
        ]:
            found = restriction(text)
            self.assertIsNotNone(found, text)
            self.assertEqual(found[0], tag, text)

    def test_polygraph_law_boilerplate_is_not_a_clearance(self):
        self.assertIsNone(restriction("Employee Polygraph Protection Act (EPPA)"))


def job(title):
    return SimpleNamespace(id="x", title=title, company="Example")


class TitleRuleTests(unittest.TestCase):
    rules = {"exclude_senior_titles": True, "exclude_other_disciplines": True}

    def test_senior_titles_are_dropped(self):
        for title in ["Staff Software Engineer", "Software Dev Engineer III - AMZ1", "Staff+ Software Engineer",
                      "Software Dev Engineer II - AMZ10587293", "Software Engineer 2", "Mid-Level Backend Engineer",
                      "Software Security Architect"]:
            self.assertIsNotNone(_seniority(job(title), self.rules), title)

    def test_entry_level_titles_survive(self):
        for title in ["Member of Technical Staff", "Software Engineer I", "Software Engineer II, Early Career",
                      "Software Engineer II New College Grad- Master's (Chandler, AZ)",
                      "Software Engineer - Associate or Experienced", "Entry to Mid-Level Software Engineer",
                      "Full-Stack Software Engineer - Level I / Level II", "New Grad Software Engineer 2027"]:
            self.assertIsNone(_seniority(job(title), self.rules), title)

    def test_other_disciplines_are_dropped_but_software_is_not(self):
        self.assertIsNotNone(_discipline(job("Mechanical Engineer (Entry Level)"), self.rules))
        self.assertIsNotNone(_discipline(job("Entry-Level Civil Engineer"), self.rules))
        self.assertIsNone(_discipline(job("Software Engineer"), self.rules))
        self.assertIsNone(_discipline(job("Machine Learning Engineer"), self.rules))

    def test_rules_are_off_unless_configured(self):
        self.assertIsNone(_seniority(job("Staff Software Engineer"), {}))
        self.assertIsNone(_discipline(job("Mechanical Engineer"), {}))


class RankingTests(unittest.TestCase):
    def test_technology_coverage_names_what_is_missing(self):
        resume = {"python", "postgresql", "docker", "pytorch"}
        points, why = scoring._coverage_points("We use Python, PostgreSQL, Docker and Kubernetes on AWS.", resume)
        self.assertIsNotNone(points)
        self.assertIn("missing AWS, Kubernetes", why)
        low, _ = scoring._coverage_points("Kotlin, Swift, React and GraphQL.", resume)
        self.assertLess(low, points)

    def test_too_few_named_technologies_is_not_judged(self):
        self.assertIsNone(scoring._coverage_points("Python required.", {"python"})[0])

    def test_embedded_and_qa_titles_rank_below_core_titles(self):
        self.assertEqual(scoring._role_points("Software Engineer")[0], 40)
        self.assertLess(scoring._role_points("Embedded Software Engineer")[0], 40)
        self.assertLess(scoring._role_points("Software QA Engineer")[0], 40)

    def test_seattle_and_california_get_the_location_bonus(self):
        for loc in ["Seattle, WA", "Redmond, WA", "San Francisco", "Palo Alto, CA",
                    "San Jose, California, United States", "San Diego, CA"]:
            self.assertGreater(scoring._location_points({"location": loc})[0], 0, loc)
        for loc in ["Austin, TX", "Washington, DC", "New York City", ""]:
            self.assertEqual(scoring._location_points({"location": loc})[0], 0, loc)


if __name__ == "__main__":
    unittest.main()

import tempfile
import unittest
from pathlib import Path

from jobFilter.models import Job
from jobFilter.store import Store
from jobFilter.suitability import assess


class SuitabilityTests(unittest.TestCase):
    def row(self, **screen):
        return {'job': {}, 'screening': {'status': 'ok', 'new_grad_fit': True,
                'requires_citizenship': False, 'verdict': 'likely', **screen}}

    def test_uncertainty_is_not_a_rejection(self):
        for row in ({'job': {}}, self.row(verdict='unlikely'), self.row(new_grad_fit=None),
                    self.row(status='failed'), {'job': {}, 'filter_reason': "country ? not in ['US']"},
                    {'job': {}, 'filter_reason': 'experience not stated in posting'},
                    {'job': {'visa_sponsorship': None}}):
            with self.subTest(row=row):
                self.assertEqual(assess(row)['state'], 'needs_review')

    def test_clear_blockers_and_positive_evidence(self):
        self.assertEqual(assess(self.row())['state'], 'suitable')
        for row in (self.row(new_grad_fit=False), self.row(statement='no_sponsorship'),
                    self.row(requires_citizenship=True),
                    {**self.row(), 'filter_reason': "country ['IN'] not in ['US']"},
                    {**self.row(), 'job': {'min_yoe': 3}},
                    {'job': {'min_yoe': 3}},
                    # The source's own flag, before anything has screened the posting --
                    # hiring.cafe sets this False for "Does Not Offer Sponsorship" and for
                    # "U.S. Citizenship is Required", and it was being silently dropped to
                    # 'unknown' (only `is True` was checked), leaving the job Needs review.
                    {'job': {'visa_sponsorship': False}}):
            with self.subTest(row=row):
                review = assess(row)
                self.assertEqual(review['state'], 'not_suitable')
                self.assertTrue(review['reasons'])

    def test_employer_filing_history_does_not_overrule_what_the_posting_says(self):
        """Found live: 27 postings hiring.cafe marks "Does Not Offer
        Sponsorship" were sitting Suitable because a screening had returned
        `likely`. Every one of those screenings reported `statement:
        not_mentioned` -- the model never sees the source's field, so it fell
        back to filing history, which answers a question about the employer,
        not about this req."""
        row = {**self.row(verdict='likely', statement='not_mentioned'),
               'job': {'visa_sponsorship': False}}
        self.assertEqual(assess(row)['state'], 'not_suitable')
        self.assertIn('Sponsorship explicitly not supported', assess(row)['reasons'])

    def test_but_reading_the_posting_does_overrule_it(self):
        """`sponsors` means the model found the statement in the body. That is
        the same kind of evidence as the source's flag, and fresher."""
        row = {**self.row(statement='sponsors'), 'job': {'visa_sponsorship': False}}
        self.assertEqual(assess(row)['state'], 'suitable')

    def test_one_year_minimum_is_needs_review_not_suitable(self):
        """2026-12-07: Skydio "Autonomy Software Engineer" asks for "1+ years of
        production code for autonomous robots". It passes max_min_yoe=1 and the
        screening calls it new-grad fit, but it should not read as a clear yes."""
        row = {**self.row(), 'job': {'min_yoe': 1}}
        review = assess(row)
        self.assertEqual(review['state'], 'needs_review')
        self.assertIn('1 year', review['reasons'][0])
        self.assertEqual(review['tags']['new_grad'], 'yes')   # the tag itself is unchanged
        for yoe in (None, 0):
            with self.subTest(min_yoe=yoe):
                self.assertEqual(assess({**self.row(), 'job': {'min_yoe': yoe}})['state'], 'suitable')

    def test_experience_ceiling_follows_the_title_tier_like_the_scan_rule(self):
        """A "New Grad" title may ask for up to max_min_yoe_titled_new_grad: the
        scan lets those in, so suitability must not then reject them for it."""
        rules = {'max_min_yoe': 1, 'max_min_yoe_titled_new_grad': 3}
        def state(title, yoe):
            return assess({**self.row(), 'job': {'title': title, 'min_yoe': yoe}}, rules=rules)
        self.assertEqual(state('Software Engineer, New Grad 2027', 1)['state'], 'suitable')
        two = state('Software Engineer, New Grad 2027', 2)
        self.assertEqual(two['state'], 'needs_review')
        self.assertIn('2 years', two['reasons'][0])
        self.assertEqual(state('Software Engineer, New Grad 2027', 4)['state'], 'not_suitable')
        self.assertEqual(state('Software Engineer', 2)['state'], 'not_suitable')
        self.assertEqual(state('Software Engineer', 1)['state'], 'needs_review')
        # Unscreened: the automatic new-grad tag uses the same ceiling.
        unscreened = assess({'job': {'title': 'New Grad Software Engineer', 'min_yoe': 2}}, rules=rules)
        self.assertEqual(unscreened['auto_tags']['new_grad'], 'yes')

    def test_tagging_new_grad_by_hand_settles_a_one_year_minimum(self):
        row = {**self.row(), 'job': {'min_yoe': 1}, 'review_overrides': {'tags': {'new_grad': 'yes'}}}
        self.assertEqual(assess(row)['state'], 'suitable')
        row['review_overrides'] = {'tags': {'new_grad': 'no'}}
        self.assertEqual(assess(row)['state'], 'not_suitable')

    def test_overrides_and_reset_are_state_transitions(self):
        row = self.row(statement='no_sponsorship')
        self.assertEqual(assess(row)['state'], 'not_suitable')
        row['review_overrides'] = {'conclusion': 'needs_review'}
        self.assertEqual(assess(row)['state'], 'needs_review')
        self.assertEqual(assess(row)['automatic_state'], 'not_suitable')
        row['review_overrides'] = {'tags': {'sponsorship': 'supported'}}
        self.assertEqual(assess(row)['state'], 'suitable')
        row['review_overrides']['conclusion'] = 'not_suitable'
        self.assertEqual(assess(row)['state'], 'not_suitable')
        row['review_overrides'] = {'conclusion': None, 'tags': {}}
        self.assertEqual(assess(row)['state'], 'not_suitable')

    def test_manual_edits_survive_screening_rescan_and_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'jobs.db'
            store = Store(path)
            job = Job.from_hit({'objectID': 'fixture'})
            try:
                store.upsert_many([job], 'first')
                store.save_job_review(job.id, {'conclusion': 'suitable', 'tags': {'new_grad': 'yes'},
                                              'custom_tags': [' priority ', 'priority']})
                store.save_screening(job.id, {'status': 'ok', 'statement': 'no_sponsorship', 'new_grad_fit': False})
                store.upsert_many([job], 'second')
                review = store.query()[0]['review']
                self.assertEqual(review['state'], 'suitable')
                self.assertEqual(review['automatic_state'], 'not_suitable')
                self.assertEqual(review['custom_tags'], ['priority'])
            finally:
                store.close()
            store = Store(path)
            try:
                self.assertEqual(store.get(job.id)['review']['override'], 'suitable')
                reset = store.save_job_review(job.id, {'conclusion': None, 'tags': {}})
                self.assertEqual(reset['review']['state'], 'not_suitable')
                self.assertEqual(reset['review']['custom_tags'], ['priority'])
                self.assertEqual(store.list_applications(), [])
            finally:
                store.close()

    def test_invalid_edits_leave_saved_review_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / 'jobs.db')
            try:
                job = Job.from_hit({'objectID': 'fixture'})
                store.upsert_many([job], 'first')
                before = store.save_job_review(job.id, {'conclusion': 'not_suitable'})['review']
                for changes in ({'conclusion': 'submitted'}, {'tags': {'new_grad': 'maybe'}},
                                {'tags': {'invented': 'yes'}}, {'custom_tags': ['x' * 51]},
                                {'custom_tags': 'text'}, {'extra': True}):
                    with self.assertRaises(ValueError):
                        store.save_job_review(job.id, changes)
                    self.assertEqual(store.get(job.id)['review'], before)
                with self.assertRaisesRegex(ValueError, 'Unknown job'):
                    store.save_job_review('missing', {})
            finally:
                store.close()

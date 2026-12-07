import unittest
from unittest.mock import Mock, patch

from jobFilter.descriptions import fetch_description


class YCDescriptionTests(unittest.TestCase):
    def setUp(self):
        self.row = {'id': 'hc-id', 'job': {'via': 'hiringcafe',
                    'apply_url': 'https://www.ycombinator.com/careers?job_id=97346'}}

    def test_original_visa_field_precedes_description_and_aggregator(self):
        response = Mock()
        response.json.return_value = {'job': {'id': 97346,
            'pretty_sponsors_visa': 'US citizen/visa only',
            'description': '<p>We are willing to sponsor certain visas.</p>'}}
        with patch('jobFilter.descriptions.requests.get', return_value=response) as get, \
             patch('jobFilter.descriptions.HiringCafeClient') as hc:
            text = fetch_description(self.row)
        self.assertTrue(text.startswith('YC Visa Sponsorship: US citizen/visa only'))
        self.assertIn('willing to sponsor', text)
        self.assertIn('/embed/y-combinator/jobs/97346', get.call_args.args[0])
        hc.assert_not_called()

    def test_failed_original_verification_is_not_silently_hidden(self):
        with patch('jobFilter.descriptions.requests.get', side_effect=RuntimeError('offline')):
            self.assertIn('verification unavailable', fetch_description(self.row))

    def test_other_hiringcafe_jobs_keep_existing_fetcher(self):
        self.row['job']['apply_url'] = 'https://example.com/jobs/123'
        with patch('jobFilter.descriptions.HiringCafeClient') as hc:
            hc.return_value.job_description_text.return_value = 'Original description'
            self.assertEqual(fetch_description(self.row), 'Original description')


class GenericFallbackTests(unittest.TestCase):
    """Why these exist: the automatic pre-screen reads every posting it has not
    read yet, and 65% of what this install could not read was an ATS too small
    to deserve its own adapter. Two generic layers cover those, and the risk
    they add is storing the WRONG page as a job's description -- an aggregator
    sometimes carries a board's search URL instead of a posting URL."""

    def page(self, html):
        response = Mock(text=html, status_code=200)
        response.raise_for_status.return_value = None
        return patch('jobFilter.descriptions.requests.get', return_value=response)

    def row(self, url='https://careers-example.icims.com/jobs/5179/job'):
        return {'id': 'j1', 'job': {'via': 'speedyapply', 'apply_url': url}}

    def test_job_posting_markup_is_preferred_over_the_page(self):
        html = ('<html><script type="application/ld+json">'
                '{"@type":"JobPosting","description":"<p>Build backend services in Go.</p>"}'
                '</script><body>nav junk</body></html>')
        with self.page(html):
            self.assertEqual(fetch_description(self.row()).strip(), 'Build backend services in Go.')

    def test_a_server_rendered_posting_is_read_as_a_page(self):
        body = 'Responsibilities: build services. Minimum qualifications: a bachelor degree. ' * 30
        with self.page(f'<html><body><div>{body}</div></body></html>'):
            text = fetch_description(self.row())
        self.assertIn('Minimum qualifications', text)

    def test_a_single_page_app_shell_is_left_unread_not_stored_as_the_posting(self):
        """Storing 300 characters of chrome would mark the job read for good."""
        with self.page('<html><body><div id="root"></div><noscript>Enable JS</noscript></body></html>'):
            self.assertEqual(fetch_description(self.row()), '')

    def test_a_board_search_page_is_not_stored_as_this_jobs_description(self):
        """Long enough to pass a size test, and about no job in particular."""
        nav = 'Search jobs Menu About Us Locations Benefits Sign in Students Military ' * 40
        with self.page(f'<html><body>{nav}</body></html>'):
            self.assertEqual(fetch_description(self.row()), '')

    def test_scripts_do_not_become_the_description(self):
        html = ('<html><head><script>window.sLogger={log:function(){}};var endpoint="https://x";</script>'
                '</head><body>' + 'Responsibilities: ship code. You will write Go. ' * 40 + '</body></html>')
        with self.page(html):
            text = fetch_description(self.row())
        self.assertNotIn('sLogger', text)
        self.assertIn('Responsibilities', text)


class AtsAdapterTests(unittest.TestCase):
    def json_response(self, payload):
        response = Mock(status_code=200)
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        return patch('jobFilter.descriptions.requests.get', return_value=response)

    def test_workable_uses_its_api_because_the_apply_page_is_a_single_page_app(self):
        row = {'id': 'j1', 'job': {'via': 'simplify',
               'apply_url': 'https://apply.workable.com/serko-ltd/j/2BD3D4F4DE/'}}
        with self.json_response({'description': '<p>Write services.</p>',
                                 'requirements': '<p>Bachelor degree.</p>'}) as get:
            text = fetch_description(row)
        self.assertIn('/api/v2/accounts/serko-ltd/jobs/2BD3D4F4DE', get.call_args.args[0])
        self.assertIn('Write services', text)
        self.assertIn('Bachelor degree', text)

    def test_bamboohr_reads_the_detail_endpoint(self):
        row = {'id': 'j1', 'job': {'via': 'speedyapply',
               'apply_url': 'https://usan.bamboohr.com/careers/204/'}}
        with self.json_response({'result': {'jobOpening': {'description': '<p>Recent grad role.</p>'}}}) as get:
            text = fetch_description(row)
        self.assertIn('usan.bamboohr.com/careers/204/detail', get.call_args.args[0])
        self.assertIn('Recent grad role', text)

    def test_an_ashby_id_missing_from_the_board_is_a_closed_posting(self):
        row = {'id': 'j1', 'job': {'via': 'ashby',
               'apply_url': 'https://jobs.ashbyhq.com/coderabbit/50e51501-4421-496f-95ea-c793aed3bd51'}}
        with self.json_response({'jobs': [{'id': 'other-id', 'descriptionPlain': 'Not this one'}]}):
            self.assertEqual(fetch_description(row), '')

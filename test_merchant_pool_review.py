from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from merchant_enrichment import assess
from merchant_pool_review import dashboard_progress, disposition, require_idle_map_queue


SUBJECT = {
    'id':'observation:'+'9'*64, 'business_name':'Harbor Quill Books',
    'city':'Omak', 'state':'WA', 'formatted_address':'51 Main St, Omak, WA',
    'phone':'5095550123', '_public_only':True,
}
HOME = {
    'url':'https://harborquillbooks.example/', 'requested_url':'http://harborquillbooks.example/',
    'text':'Harbor Quill Books is an independent bookstore at 51 Main St, Omak, WA.',
    'status':200,
}


class MerchantPoolReviewTest(unittest.TestCase):
    def test_failed_map_head_only_allows_review_when_maps_are_idle_and_paused(self):
        queue = {'maps_queue_paused': True, 'maps_queue_head': {'status': 'failed'}, 'runs': []}
        require_idle_map_queue(queue)
        for unsafe in ({'maps_queue_paused': False}, {'maps_queue_head': {'status': 'running'}},
                       {'runs': [{'source': 'browser_maps', 'status': 'running'}]}):
            with self.subTest(unsafe=unsafe), self.assertRaises(RuntimeError):
                require_idle_map_queue({**queue, **unsafe})

    def test_overview_separates_round_retry_evidence_and_plan_check(self):
        data_root = Path(self.enterContext(TemporaryDirectory()))
        backup = data_root / 'backup'
        run = backup / 'merchant-pool-review-test'
        run.mkdir(parents=True)
        reason = 'verify_saved_website'
        timestamp = '2026-12-04T07:07:43+00:00'
        summary = {
            'census': {'management_rows': 9}, 'updated_at': timestamp,
            'counts': {reason: {'complete': 2, 'queued': 1, 'network_error': 2, 'no_public_email': 1},
                       'pilot': {'complete': 1}, 'identity_review': {'identity_review': 2}},
            'plan_check': {'checked_at': timestamp, 'checked': 2, 'eligible': 1, 'eligible_ids': ['email']},
        }
        (run / 'progress.json').write_text(json.dumps(summary), encoding='utf-8')
        results = {key: {'reason': reason, 'state': state, 'attempts': attempts}
                   for key, state, attempts in [('email', 'complete', 1), ('unsaved', 'complete', 1),
                      ('retry', 'network_error', 1), ('exhausted', 'network_error', 2),
                      ('without', 'no_public_email', 1)]}
        results['pilot'] = {'reason': 'pilot', 'state': 'complete', 'attempts': 1}
        progress_file = data_root / 'merchant-pool-review-progress.json'
        progress_file.write_text(json.dumps({**summary, 'results': results}), encoding='utf-8')
        with closing(sqlite3.connect(data_root / 'merchant-enrichment.sqlite3')) as db, db:
            db.execute('CREATE TABLE enrichment_items (job_id TEXT, merchant_id TEXT, state TEXT)')
            job = 'merchant-pool-review-' + run.name
            db.executemany('INSERT INTO enrichment_items VALUES (?,?,?)',
                           [(job, 'email', 'complete'), (job, 'pilot', 'complete'),
                            (job, 'without', 'no_public_email'), ('another-job', 'unsaved', 'complete')])
        with patch('merchant_pool_review._runner_state', return_value='stopped'):
            progress = dashboard_progress(data_root, backup)
            self.assertEqual(progress, {'total': 6, 'finished': 4, 'retry': 1, 'network_retry': 1, 'queued': 1,
                             'remaining': 2, 'network_errors': 2, 'percent': 66.7, 'email_verified': 2,
                             'saved': {'total': 2, 'email': 1, 'no_public_email': 1},
                             'plan_check': {'checked_at': timestamp, 'checked': 2, 'eligible': 1},
                             'state': 'stopped', 'updated_at': timestamp, 'last_success_at': None})
            (run / 'pause').touch()
            self.assertEqual(dashboard_progress(data_root, backup)['state'], 'paused')

    def test_requires_address_or_phone_and_keeps_https_category_proof(self):
        self.assertEqual(assess(SUBJECT,{'pages':[{**HOME,
            'text':'Harbor Quill Books in Omak, find us at 88 Main St.'}]})['state'],'identity_review')
        result = assess(SUBJECT,{'pages':[{**HOME,'text':HOME['text']+' Email hello@harborquillbooks.example'}]})
        self.assertEqual(result['state'],'complete')
        self.assertEqual(result['website'],HOME['url'])
        self.assertIn('independent bookstore',{proof['value'] for proof in result['evidence']})

    def test_unread_contact_page_is_failure_and_forms_are_distinct(self):
        contact = {'url':HOME['url']+'contact','status':503}
        self.assertEqual(assess(SUBJECT,{'pages':[HOME,contact]})['state'],'network_error')
        form = {**contact,'status':200,'contact_form_present':True}
        result = assess(SUBJECT,{'pages':[HOME,form]})
        self.assertEqual(result['state'],'no_public_email')
        self.assertTrue(result['contact_form_present'])

    def test_source_conflict_is_research_only_even_with_full_address(self):
        self.assertEqual(disposition({**SUBJECT,'identity_issue':True}),'research_identity')
        self.assertEqual(disposition({**SUBJECT,'identity_issue':True,'phone':'','formatted_address':''}),
                         'identity_review')


if __name__ == '__main__':
    unittest.main()

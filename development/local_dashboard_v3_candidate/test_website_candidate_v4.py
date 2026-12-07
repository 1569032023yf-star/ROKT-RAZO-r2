import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from local_dashboard_v3_candidate import data


class WebsiteCandidateTest(unittest.TestCase):
    def test_filter_includes_third_party_and_invalid_urls_without_claiming_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / 'fixture.sqlite'
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute('''CREATE TABLE lead_discovery_results(id INTEGER,active_city_id INTEGER,
                    business_name TEXT,formatted_address TEXT,city TEXT,state TEXT,phone TEXT,
                    contact_form_url TEXT,website TEXT,source_url TEXT,provider TEXT,query_family TEXT,
                    discovered_at TEXT,validation_status TEXT,rejection_reason TEXT,
                    history_crosscheck_result TEXT,linked_lead_id INTEGER,evidence_url TEXT,official_match INTEGER)''')
                conn.execute('CREATE TABLE leads(id INTEGER,email TEXT,review_reason_code TEXT,review_reason_detail TEXT)')
                conn.executemany('''INSERT INTO lead_discovery_results(id,active_city_id,business_name,website,validation_status)
                    VALUES(?,5,?,?,'manual_review_needed')''', [
                        (1,'No site',''), (2,'Social','https://shop.facebook.com/test'),
                        (3,'Candidate','https://merchant.example.test'), (4,'Invalid','ftp://invalid.test'),
                        (5,'Lookalike','https://facebook.com.example.test')])
            rows = data.retained(db, 5, reason='website')
            self.assertEqual(rows['total'], 3)
            self.assertEqual([row['id'] for row in rows['items']], [1, 2, 4])
            self.assertEqual(data.website_candidate('https://example.test'), 'candidate')
            self.assertEqual(data.website_candidate('https://facebook.com'), 'third_party')
            self.assertEqual(data.website_candidate('https://example.test:bad'), 'invalid')
            self.assertEqual(data.website_candidate('https://example.test:65536'), 'invalid')
            with closing(sqlite3.connect(db)) as conn:
                self.assertEqual(conn.execute('SELECT count(*) FROM lead_discovery_results').fetchone()[0], 5)


if __name__ == '__main__':
    unittest.main()

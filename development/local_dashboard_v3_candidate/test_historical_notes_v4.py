import sqlite3
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path

from local_dashboard_v3_candidate import data, historical_notes, places, retained_notes
from local_dashboard_v3_candidate.server import Dashboard, handler


class HistoricalNotesTests(unittest.TestCase):
    def test_source_identity_local_versions_and_offline_readback(self):
        chosen = next(p for p in places.load() if p['state'] == 'NY' and
                      p['name'] == 'Lake Placid')
        other = next(p for p in places.load() if p['state'] == 'NY' and
                     p['name'] == 'Albany')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); db = root / 'source.sqlite'; store = root / 'local'
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute('''CREATE TABLE leads(id INTEGER PRIMARY KEY,store_name TEXT,city TEXT,
                    state TEXT,formatted_address TEXT,official_website TEXT,email TEXT,contact_form_url TEXT,
                    evidence_url TEXT,collected_at TEXT,status TEXT)''')
                conn.execute('INSERT INTO leads VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (9, 'Synthetic store', 'Lake Placid', 'NY', '1 Test Road', '', '', '',
                     'https://source.example.test', '2026-01-01', 'manual_review_needed'))
            entry = {'place_id': chosen['id'], 'lead_id': 9, 'revision': 0,
                     'website': 'https://manual.example.test', 'email': 'redacted@example.invalid',
                     'contact': '', 'note': 'first', 'evidence': 'user supplied', 'verified': False}
            with self.assertRaises(ValueError):
                historical_notes.save(store, db, dict(entry, place_id=other['id']))
            result = historical_notes.save(store, db, entry)
            self.assertFalse(result['production_updated'])
            self.assertFalse(result['send_authorized'])
            with self.assertRaises(retained_notes.VersionConflict):
                historical_notes.save(store, db, entry)
            entry.update(revision=1, note='second', verified=True)
            historical_notes.save(store, db, entry)
            self.assertEqual(data.historical_leads(db, chosen['id'], search='syntHETic')['total'], 1)
            self.assertEqual(data.historical_leads(db, chosen['id'], search='no match')['total'], 0)
            self.assertEqual(historical_notes.saved_for_place(store, chosen['id'], search='SYNTHETIC')['total'], 1)
            self.assertEqual(historical_notes.saved_for_place(store, chosen['id'], search='other')['total'], 0)
            for reason in ('email', 'website'):
                self.assertEqual(data.historical_leads(db, chosen['id'], reason=reason)['total'], 1)
                self.assertEqual(historical_notes.saved_for_place(store, chosen['id'], reason=reason)['total'], 0)
            with self.assertRaises(ValueError):
                historical_notes.saved_for_place(store, chosen['id'], reason='unknown')
            with closing(sqlite3.connect(db)) as conn, conn:
                self.assertEqual(conn.execute('SELECT email FROM leads WHERE id=9').fetchone()[0], '')
                conn.execute('DELETE FROM leads')
            read = historical_notes.read(store, db, chosen['id'], 9)
            self.assertEqual(read['source']['store_name'], 'Synthetic store')
            self.assertEqual([item['note'] for item in read['versions']], ['second', 'first'])
            self.assertEqual(read['versions'][0]['email'], 'redacted@example.invalid')
            cities = historical_notes.saved_cities(store)
            self.assertEqual([(v['place']['id'], v['count']) for v in cities['items']], [(chosen['id'], 1)])
            saved = historical_notes.saved_for_place(store, chosen['id'])
            self.assertEqual(saved['total'], 1)
            self.assertTrue(saved['snapshot_only'])
            self.assertEqual(saved['items'][0]['store_name'], 'Synthetic store')
            self.assertEqual(saved['items'][0]['local_annotation']['note'], 'second')
            self.assertEqual(historical_notes.saved_for_place(store, other['id'])['total'], 0)
            with self.assertRaises(ValueError):
                historical_notes.saved_for_place(store, chosen['id'], 0)
            with self.assertRaises(ValueError):
                historical_notes.read(store, db, other['id'], 9)

    def test_http_save_requires_session_and_token(self):
        place = next(p for p in places.load() if p['state'] == 'NY' and p['name'] == 'Lake Placid')
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp); db = root / 'source.sqlite'; store = root / 'local'
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute('''CREATE TABLE leads(id INTEGER PRIMARY KEY,store_name TEXT,city TEXT,
                    state TEXT,formatted_address TEXT,official_website TEXT,email TEXT,contact_form_url TEXT,
                    evidence_url TEXT,collected_at TEXT,status TEXT)''')
                conn.execute('INSERT INTO leads VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                    (9,'Test','Lake Placid','NY','','','','','','',''))
            app = Dashboard(store, db)
            http = ThreadingHTTPServer(('127.0.0.1', 0), handler(app))
            thread = threading.Thread(target=http.serve_forever, daemon=True); thread.start()
            try:
                url = f'http://127.0.0.1:{http.server_port}/api/historical-notes'
                value = {'place_id':place['id'], 'lead_id':9, 'revision':0, 'website':'',
                         'email':'redacted@example.invalid', 'contact':'', 'note':'local', 'evidence':'', 'verified':False}
                def request(headers):
                    return urllib.request.Request(url, data=json.dumps(value).encode(), method='POST',
                                                  headers={'Content-Type':'application/json', **headers})
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(request({}))
                self.assertEqual(denied.exception.code, 403)
                cookie = {'Cookie': 'dashboard_session=' + app.cookie}
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(request(cookie))
                self.assertEqual(denied.exception.code, 403)
                with urllib.request.urlopen(request({**cookie, 'X-Dashboard-Token':app.csrf})) as response:
                    self.assertEqual(json.load(response)['revision'], 1)
                query = urllib.request.Request(url + f'?place={place["id"]}&id=9', headers=cookie)
                with urllib.request.urlopen(query) as response:
                    self.assertEqual(json.load(response)['versions'][0]['email'], 'redacted@example.invalid')
                listing = urllib.request.Request(url.replace('historical-notes', 'historical-leads') +
                                                 f'?place={place["id"]}', headers=cookie)
                with urllib.request.urlopen(listing) as response:
                    item = json.load(response)['items'][0]
                    self.assertEqual(item['email'], '')
                    self.assertEqual(item['local_annotation']['email'], 'redacted@example.invalid')
                saved_url = url.replace('historical-notes', 'historical-saved') + f'?place={place["id"]}'
                with self.assertRaises(urllib.error.HTTPError) as denied:
                    urllib.request.urlopen(saved_url)
                self.assertEqual(denied.exception.code, 403)
                with urllib.request.urlopen(urllib.request.Request(saved_url, headers=cookie)) as response:
                    self.assertEqual(json.load(response)['items'][0]['local_annotation']['email'], 'redacted@example.invalid')
            finally:
                http.shutdown(); http.server_close(); thread.join()


if __name__ == '__main__':
    unittest.main()

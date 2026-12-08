import base64
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import closing
from http.server import ThreadingHTTPServer
from email import policy
from email.parser import BytesParser

from local_dashboard_v3_candidate import templates
from local_dashboard_v3_candidate.server import Dashboard, handler


class TemplateWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Path(self.tmp.name) / 'store'

    def tearDown(self):
        self.tmp.cleanup()

    def test_mailing_address_details_preserve_legacy_database_and_email_snapshot(self):
        self.store.mkdir()
        with closing(sqlite3.connect(self.store / 'template_workspace.sqlite3')) as db, db:
            db.execute('CREATE TABLE company_mailing_address (id INTEGER PRIMARY KEY, address TEXT NOT NULL)')
            db.execute("INSERT INTO company_mailing_address VALUES (1, 'Fixture Road, China')")
        old = templates.mailing_address(self.store)
        self.assertTrue(old['configured'])
        self.assertEqual(old['region_label'], '')
        base = {'subject': 'Fixture', 'body': 'Reply unsubscribe.', 'html': '<p>Reply unsubscribe.</p>'}
        location = {'country': 'US'}
        legacy = templates.freeze_customer_address(self.store, base, location)
        templates.require_customer_address(self.store, legacy, 'US')
        settings = {'address': 'Fixture Road, China', 'source_address': '原始地址',
                    'region_label': 'CN.SZ', 'confirmed': True}
        result = templates.save_mailing_address(self.store, settings)
        self.assertEqual(templates.mailing_address(self.store), result)
        with self.assertRaisesRegex(ValueError, '重新生成预览'):
            templates.require_customer_address(self.store, legacy, 'US')
        snapshot = templates.freeze_customer_address(self.store, base, location)
        templates.require_customer_address(self.store, snapshot, 'US')
        self.assertIn('CN.SZ\nFixture Road, China', snapshot['body'])
        self.assertIn('CN.SZ<br>Fixture Road, China', snapshot['html'])
        self.assertNotIn('原始地址', snapshot['html']+snapshot['body'])
        self.assertIn('Reply unsubscribe.', snapshot['html'])
        with self.assertRaises(ValueError):
            templates.save_mailing_address(self.store, {**settings, 'address': 'CN.SZ'})

    def test_versions_preserve_prior_content_assets_and_do_not_publish(self):
        raw = b'\x89PNG\r\n\x1a\nfixture-content'
        image = templates.save_asset(self.store, {'data': base64.b64encode(raw).decode()})
        first = templates.save(self.store, {'revision': 0, 'subject': 'Hello {{merchant_name}}',
            'html': '<img src="' + image['cid'] + '">', 'text': 'Hello'})
        second = templates.save(self.store, {'revision': 1, 'subject': 'Changed', 'html': '', 'text': 'Text'})
        loaded = templates.read(self.store)
        self.assertFalse(first['production_published'])
        self.assertFalse(second['production_published'])
        self.assertEqual([v['version'] for v in loaded['versions']], [2, 1])
        self.assertEqual(loaded['versions'][1]['subject'], 'Hello {{merchant_name}}')
        self.assertEqual(loaded['versions'][1]['asset_ids'], [image['asset_id']])
        self.assertEqual(base64.b64decode(templates.asset(self.store, image['asset_id'])['data']), raw)
        with self.assertRaises(templates.VersionConflict):
            templates.save(self.store, {'revision': 1, 'subject': 'stale', 'html': '', 'text': ''})

    def test_images_and_subjects_fail_closed(self):
        for data in ('not base64!', base64.b64encode(b'<svg onload=x>').decode()):
            with self.assertRaises(ValueError):
                templates.save_asset(self.store, {'data': data})
        with self.assertRaises(ValueError):
            templates.save(self.store, {'revision': 0, 'subject': 'x\nBcc: x', 'html': '', 'text': ''})
        with self.assertRaises(ValueError):
            templates.save(self.store, {'revision': 0, 'subject': 'x',
                'html': '<img src="cid:' + 'a' * 64 + '@rokt-local">', 'text': ''})
        self.assertEqual(templates.read(self.store)['versions'], [])

    def test_concurrent_writers_have_one_winner(self):
        templates.read(self.store)
        barrier = threading.Barrier(2)
        results = []
        def write(name):
            barrier.wait()
            try:
                templates.save(self.store, {'revision': 0, 'subject': name, 'html': '', 'text': ''})
                results.append('saved')
            except templates.VersionConflict:
                results.append('conflict')
        threads = [threading.Thread(target=write, args=(str(i),)) for i in range(2)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertCountEqual(results, ['saved', 'conflict'])
        self.assertEqual(len(templates.read(self.store)['versions']), 1)

    def test_sample_uses_selected_immutable_version_and_embeds_images(self):
        raw = b'\x89PNG\r\n\x1a\nfixture-content'
        image = templates.save_asset(self.store, {'data': base64.b64encode(raw).decode()})
        templates.save(self.store, {'revision': 0, 'subject': 'Hello {{merchant_name}}',
            'html': '<p>{{product_name}}</p><img src="' + image['cid'] + '">',
            'text': 'Hello {{contact_name}}'})
        templates.save(self.store, {'revision': 1, 'subject': 'Changed', 'html': 'new', 'text': 'new'})
        result = templates.sample_message(self.store, 1)
        self.assertTrue(result['sample_only'])
        self.assertFalse(result['send_authorized'])
        self.assertEqual(result['asset_ids'], [image['asset_id']])
        message = BytesParser(policy=policy.default).parsebytes(base64.b64decode(result['data']))
        self.assertEqual(str(message['Subject']), 'Hello Example Toy Store')
        self.assertIsNone(message['To'])
        self.assertIsNone(message['From'])
        self.assertEqual(message.get_body(preferencelist=('plain',)).get_content().strip(), 'Hello Alex')
        self.assertIn('ROKT &amp; RAZO', message.get_body(preferencelist=('html',)).get_content())
        attachments = [part for part in message.walk() if part.get_content_type() == 'image/png']
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].get_payload(decode=True), raw)
        self.assertEqual(attachments[0]['Content-ID'], '<' + image['asset_id'] + '@rokt-local>')

    def test_sample_rejects_invalid_variables_and_tampered_asset(self):
        image = templates.save_asset(self.store, {'data': base64.b64encode(b'\x89PNG\r\n\x1a\nfixture').decode()})
        templates.save(self.store, {'revision': 0, 'subject': 'Hello', 'html': '{{unknown}}', 'text': 'Hi'})
        with self.assertRaises(ValueError):
            templates.sample_message(self.store, 1)
        templates.save(self.store, {'revision': 1, 'subject': 'Hello',
            'html': '<img src="' + image['cid'] + '">', 'text': 'Hi'})
        conn = templates._connect(self.store)
        try:
            conn.execute('UPDATE template_assets SET bytes=? WHERE asset_id=?', (b'tampered', image['asset_id']))
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(ValueError):
            templates.sample_message(self.store, 2)

    def test_http_requires_session_and_write_token(self):
        app = Dashboard(self.store, self.store / 'unused.db')
        http = ThreadingHTTPServer(('127.0.0.1', 0), handler(app))
        thread = threading.Thread(target=http.serve_forever, daemon=True)
        thread.start()
        try:
            url = 'http://127.0.0.1:' + str(http.server_port)
            body = json.dumps({'revision': 0, 'subject': 'Hello', 'html': '', 'text': ''}).encode()
            request = urllib.request.Request(url + '/api/template-save', data=body,
                headers={'Content-Type': 'application/json'}, method='POST')
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(request)
            self.assertEqual(error.exception.code, 403)
            request.add_header('Cookie', 'dashboard_session=' + app.cookie)
            request.add_header('X-Dashboard-Token', app.csrf)
            with urllib.request.urlopen(request) as response:
                saved = json.load(response)
            self.assertFalse(saved['production_published'])
            self.assertEqual(saved['version']['version'], 1)
            templates.save(self.store, {'revision': 1, 'subject': 'Preview', 'html': '<p>Sample</p>', 'text': 'Sample'})
            sample_request = urllib.request.Request(url + '/api/template-sample?version=2',
                headers={'Cookie': 'dashboard_session=' + app.cookie})
            with urllib.request.urlopen(sample_request) as response:
                sample = json.load(response)
            self.assertTrue(sample['sample_only'])
            self.assertFalse(sample['send_authorized'])
        finally:
            http.shutdown()
            http.server_close()
            thread.join()


if __name__ == '__main__':
    unittest.main()

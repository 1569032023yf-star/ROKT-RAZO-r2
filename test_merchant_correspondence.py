from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import merchant_correspondence as mail
from inventory_source.mail_account import PROFILE


class MerchantCorrespondenceTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        db_path = Path(root)/'inventory.sqlite3'

        def connect():
            db = sqlite3.connect(db_path)
            db.row_factory = sqlite3.Row
            return db

        self.workspace = SimpleNamespace(connect=connect,store=Path(root)/'store')
        with closing(connect()) as db, db:
            db.executescript('''
                CREATE TABLE lead_discovery_results (id INTEGER, linked_lead_id INTEGER);
                CREATE TABLE send_log (id INTEGER,lead_id INTEGER,email TEXT,subject TEXT,status TEXT,
                                       sent_at TEXT,message_id TEXT,plan_entry_id INTEGER);
                CREATE TABLE final_send_plan (id INTEGER,lead_id INTEGER,recipient_email TEXT,
                                              rendered_text_body TEXT,body_text TEXT);
                INSERT INTO lead_discovery_results VALUES (10,30),(30,NULL),(20,40);
                INSERT INTO send_log VALUES
                    (1,30,'store@example.invalid','Test','sent','2026-12-03','<original@example.invalid>',1),
                    (2,30,'store@example.invalid','Unsent','failed','2026-12-03','<failed@example.invalid>',2),
                    (3,40,'store@example.invalid','Other','sent','2026-12-03','<other@example.invalid>',3);
                INSERT INTO final_send_plan VALUES (1,30,'store@example.invalid','Frozen text','draft');
            ''')

    def test_correspondence_uses_explicit_lead_relationship(self):
        self.assertFalse(mail.read(self.workspace,30)['messages'])
        record, = mail.read(self.workspace,10)['messages']
        self.assertEqual((record['id'],record['body']),(1,'Frozen text'))

    def test_readonly_reply_sync_is_idempotent_and_scoped_to_one_merchant(self):
        imap = self.enterContext(patch.object(mail.imaplib,'IMAP4_SSL')).return_value
        imap.select.return_value = ('OK',[b'2'])
        sender = PROFILE['BD_IMAP_USER']
        alias = '<0123456789ABCDEF+original@example.invalid>'
        headers = {
            b'1':f'Message-ID: {alias}\r\nFrom: {sender}\r\nTo: store@example.invalid\r\nSubject: Test\r\n',
            b'2':f'Message-ID: <reply@example.invalid>\r\nFrom: store@example.invalid\r\nIn-Reply-To: {alias}\r\nSubject: Re: Test\r\n',
            b'3':'Message-ID: <other-reply@example.invalid>\r\nFrom: store@example.invalid\r\nIn-Reply-To: <other@example.invalid>\r\n',
        }

        def uid(command,arg,*parts):
            if command=='SEARCH':
                return 'OK',[b'1' if parts[0]=='TO' else b'2 3']
            assert 'BODY.PEEK' in parts[0]
            data = headers[arg] if 'HEADER' in parts[0] else 'Content-Type: text/plain\r\n\r\nHello'
            return 'OK',[(b'header',data.encode())]

        imap.uid.side_effect=uid
        settings={**PROFILE,'BD_IMAP_PASS':'fixture'}
        for _ in range(2):
            result=mail.refresh(self.workspace,10,settings)
        reply, = result['messages'][0]['replies']
        self.assertEqual((result['mail_status'],reply['body']),('已收到回复','Hello'))
        self.assertFalse(mail.read(self.workspace,20)['messages'][0]['replies'])
        self.assertTrue(all(call.kwargs.get('readonly') for call in imap.select.call_args_list))

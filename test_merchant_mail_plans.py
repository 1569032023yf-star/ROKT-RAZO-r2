from contextlib import closing
import json
from pathlib import Path
import smtplib
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from development.local_dashboard_v3_candidate import template_qa, templates
from inventory_source.mail_account import PROFILE
from mail_preview import MailPreview
import merchant_mail_plans as plans


class MerchantMailPlanTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.mail = MailPreview(self.root/'inventory.sqlite3',store=self.root)
        self.settings = {**PROFILE,'BD_SMTP_PASS':'fixture','BD_IMAP_PASS':'fixture'}
        with closing(self.mail.connect()) as db, db:
            db.executescript('''
                CREATE TABLE system_config(key TEXT PRIMARY KEY,value TEXT NOT NULL);
                CREATE TABLE lead_discovery_results(id INTEGER,linked_lead_id INTEGER);
                CREATE TABLE send_log(id INTEGER,lead_id INTEGER,email TEXT,subject TEXT,status TEXT,
                    sent_at TEXT,message_id TEXT,plan_entry_id INTEGER);
                CREATE TABLE final_send_plan(id INTEGER,lead_id INTEGER,recipient_email TEXT,plan_id TEXT,
                    template_id TEXT,rendered_subject TEXT,subject TEXT,rendered_text_body TEXT,
                    body_text TEXT,rendered_html_body TEXT,body_html TEXT);
            ''')
        templates.save(self.root,{'revision':0,'subject':'QA {{merchant_name}}',
                                  'text':'Hi {{contact_name}}','html':'<p>Hi {{contact_name}}</p>'})
        self.smtp_factory = self.enterContext(patch.object(template_qa.smtplib,'SMTP_SSL'))
        self.smtp = self.smtp_factory.return_value
        self.smtp.mail.return_value = (250,b'ok')
        self.smtp.rcpt.return_value = (250,b'ok')
        self.smtp.data.return_value = (250,b'queued')

    def test_existing_delivery_becomes_a_merchant_plan_without_resend(self):
        original = template_qa.send_internal(self.root,self.mail.path,self.settings,
            {'version':1,'recipient':plans.TEST_RECIPIENT,'confirmed':True})
        message = original['message_id']
        with closing(templates._connect(self.root)) as db, db:
            db.execute('INSERT INTO template_qa_delivery VALUES(?,?,?,?,?)',
                       (message,templates._now(),1,'<reply@example.invalid>','RE: QA'))
        plan_id = plans.prepare_internal(self.mail)['id']
        self.assertEqual(plans.prepare_internal(self.mail)['id'],plan_id)
        current = MailPreview(self.mail.path,store=self.root)
        receipt = plans.dispatch_internal(current,self.settings,plan_id,True)
        self.assertEqual((receipt['message_id'],receipt['replayed']),(message,True))
        entry, = plans.plans(current)[0]['entries']
        self.assertEqual((entry['merchant_id'],entry['to'],entry['version']),
                         (plans.TEST_MERCHANT,plans.TEST_RECIPIENT,1))
        view = plans.detail(current)
        self.assertEqual(view['correspondence']['mail_status'],'已收到回复')
        self.assertEqual(view['correspondence']['messages'][0]['replies'][0]['reply_id'],'<reply@example.invalid>')
        self.smtp.data.assert_called_once()

    def test_saved_plan_sends_once_even_when_data_outcome_is_unknown(self):
        key = plans.prepare_internal(self.mail,1)['id']
        self.smtp.data.side_effect = smtplib.SMTPServerDisconnected('after DATA')
        with self.assertRaises(ValueError):
            plans.dispatch_internal(self.mail,self.settings,key,False)
        with self.assertRaises(ValueError):
            plans.dispatch_internal(self.mail,self.settings,str(uuid4()),True)
        self.smtp_factory.assert_not_called()
        receipt = plans.dispatch_internal(self.mail,self.settings,key,True)
        self.assertEqual(receipt['state'],'unknown')
        self.assertEqual(plans.dispatch_internal(self.mail,self.settings,key,True)['message_id'],receipt['message_id'])
        self.assertEqual(plans.detail(self.mail)['correspondence']['messages'][0]['state'],'unknown')
        self.smtp.rcpt.assert_called_once_with(plans.TEST_RECIPIENT)
        self.smtp.data.assert_called_once()

    def test_sync_reuses_verified_sent_alias_without_duplicating_reply(self):
        key = plans.prepare_internal(self.mail,1)['id']
        message = plans.dispatch_internal(self.mail,self.settings,key,True)['message_id']
        alias = '<0123456789ABCDEF+' + message[1:]
        reply = '<reply@example.invalid>'
        with closing(templates._connect(self.root)) as db, db:
            db.execute('INSERT INTO template_qa_delivery VALUES(?,?,?,?,?)',
                       (message,templates._now(),1,reply,'Reply'))
            db.execute('INSERT INTO template_qa_sent_ids VALUES(?,?)',(message,alias))
        imap = self.enterContext(patch.object(template_qa.imaplib,'IMAP4_SSL')).return_value
        imap.select.return_value = ('OK',[b'1'])
        header = (f'Message-ID: {reply}\r\nFrom: {plans.TEST_RECIPIENT}\r\n'
                  f'In-Reply-To: {alias}\r\nSubject: Reply\r\n').encode()

        def uid(command, arg, *parts):
            if command=='SEARCH':
                return 'OK',[b'1']
            return 'OK',[(b'part',header if 'HEADER' in parts[0] else b'Content-Type: text/plain\r\n\r\nInternal reply')]

        imap.uid.side_effect=uid
        for _ in range(2):
            result=plans.refresh_internal(self.mail,self.settings)
            record, = result['messages'][0]['replies']
            self.assertEqual((record['reply_id'],record['body']),(reply,'Internal reply'))
        with closing(templates._connect(self.root)) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM merchant_mail_replies').fetchone()[0],1)
        self.smtp.data.assert_called_once()

    def test_external_receipt_needs_merchant_plan_recipient_and_exact_snapshot(self):
        plans.prepare_internal(self.mail,1)
        entry, = plans.plans(self.mail)[0]['entries']
        external = {**entry,'merchant_id':42,'to':'shop@example.invalid'}
        key = str(uuid4())
        with closing(self.mail.connect()) as db, db:
            db.execute('INSERT INTO dashboard_mail_preview(id,selection,entries) VALUES(?,?,?)',
                       (key,'[42]',json.dumps([external])))
            db.execute('INSERT INTO lead_discovery_results VALUES (42,72),(72,42)')
            db.execute('INSERT INTO final_send_plan VALUES (5,72,?,?,?,?,?,?,?,?,?)',
                       (external['to'],key,external['template'],None,external['subject'],None,
                        external['body'],None,external['html']))
            db.execute("INSERT INTO send_log VALUES(1,72,?,?,'sent','2026-12-03','<other@example.invalid>',5)",
                       (external['to'],'Different subject'))
        self.assertIsNone(plans.plans(self.mail)[0]['entries'][0]['receipt'])
        with closing(self.mail.connect()) as db, db:
            db.execute('UPDATE send_log SET subject=?',(external['subject'],))
        row = plans.plans(self.mail)[0]['entries'][0]
        self.assertEqual(row['receipt']['message_id'],'<other@example.invalid>')
        self.assertTrue(row['hold'])
        with self.assertRaises(ValueError):
            plans.dispatch_internal(self.mail,self.settings,key,True)
        self.smtp_factory.assert_not_called()

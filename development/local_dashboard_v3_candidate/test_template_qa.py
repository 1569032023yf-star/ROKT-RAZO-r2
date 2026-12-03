from contextlib import closing
from email import policy
from email.parser import BytesParser
import json
from pathlib import Path
import smtplib
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from . import template_qa, templates


class InternalTemplateQaTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Path(temp.name)
        self.inventory = self.store / 'inventory.sqlite3'
        with closing(sqlite3.connect(self.inventory)) as db, db:
            db.execute('CREATE TABLE system_config(key TEXT PRIMARY KEY, value TEXT NOT NULL)')
        self.settings = {'BD_SMTP_USER':'test','BD_SMTP_PASS':'fixture','BD_FROM_EMAIL':'sender@example.invalid',
                         'BD_TEST_EMAIL':'qa@example.invalid','BD_TEST_MODE':'true','ROKT_INTERNAL_QA_ENABLED':'true'}
        self.request = {'version':1,'recipient':'qa@example.invalid','confirmed':True}
        templates.save(self.store, {'revision':0,'subject':'QA {{merchant_name}}',
                                   'text':'Hi {{contact_name}}','html':'<p>Hi {{contact_name}}</p>'})
        self.smtp_factory = self.enterContext(patch.object(template_qa.smtplib,'SMTP_SSL'))
        self.smtp = self.smtp_factory.return_value
        self.smtp.mail.return_value = (250,b'ok')
        self.smtp.rcpt.return_value = (250,b'ok')
        self.smtp.data.return_value = (250,b'queued')

    def send(self, request=None, settings=None):
        return template_qa.send_internal(self.store,self.inventory,
                                         self.settings if settings is None else settings,
                                         self.request if request is None else request)

    def test_no_connection_without_exact_recipient_confirmation_or_when_paused(self):
        for request, settings in [({**self.request,'confirmed':False},self.settings),
                                  ({**self.request,'recipient':'other@example.invalid'},self.settings),
                                  (self.request,{**self.settings,'ROKT_INTERNAL_QA_ENABLED':'false'}),
                                  (self.request,{**self.settings,'BD_SMTP_SSL':'false'})]:
            with self.assertRaises(ValueError):
                self.send(request,settings)
        with closing(sqlite3.connect(self.inventory)) as db, db:
            db.execute("INSERT INTO system_config VALUES('risk_gate_status','permanent_block')")
        with self.assertRaises(ValueError):
            self.send()
        self.smtp_factory.assert_not_called()

    def test_acceptance_persists_message_and_deduplicates(self):
        receipt = self.send()
        self.assertEqual((receipt['state'],receipt['smtp_code']),('accepted',250))
        self.smtp.rcpt.assert_called_once_with('qa@example.invalid')
        message = BytesParser(policy=policy.default).parsebytes(self.smtp.data.call_args.args[0])
        self.assertEqual(message['To'], 'qa@example.invalid')
        self.assertEqual(message['Message-ID'],receipt['message_id'])
        self.assertEqual(message.get_body(('plain',)).get_content().strip(),'Hi Alex')
        self.assertEqual(template_qa.qa_state(self.store,self.inventory,self.settings)['smtp_result']['message_id'],
                         receipt['message_id'])
        self.assertTrue(self.send()['replayed'])
        self.smtp_factory.assert_called_once()
        with closing(templates._connect(self.store)) as db:
            snapshot = json.loads(db.execute('SELECT snapshot FROM template_qa_runs').fetchone()[0])
        self.assertEqual(snapshot['version'],1)
        self.assertEqual(snapshot['html'],'<p>Hi Alex</p>')

    def test_disconnect_after_data_is_unknown_and_never_replayed_to_smtp(self):
        self.smtp.data.side_effect = smtplib.SMTPServerDisconnected('after DATA')
        receipt = self.send()
        self.assertEqual(receipt['state'],'unknown')
        self.assertIsNone(receipt['smtp_code'])
        self.assertEqual(self.send()['message_id'],receipt['message_id'])
        self.smtp.data.assert_called_once()

    def test_delivery_requires_exact_thread_and_internal_sender(self):
        sent = self.send()
        message_id = sent['message_id']
        imap_factory = self.enterContext(patch.object(template_qa.imaplib,'IMAP4_SSL'))
        imap = imap_factory.return_value
        imap.select.return_value = ('OK',[b'3'])
        headers = {
            b'1': f'Message-ID: {message_id}\r\nTo: qa@example.invalid\r\n',
            b'2': f'Message-ID: <wrong@example.invalid>\r\nIn-Reply-To: {message_id}\r\nFrom: other@example.invalid\r\n',
            b'3': f'Message-ID: <reply@example.invalid>\r\nIn-Reply-To: {message_id}\r\nFrom: QA <qa@example.invalid>\r\nSubject: Reply\r\n',
        }

        def uid(command, arg, *parts):
            if command == 'SEARCH':
                return ('OK',[b'1' if parts[1] == 'Message-ID' else b'3 2'])
            self.assertIn('BODY.PEEK',parts[0])
            return ('OK',[(b'header',headers[arg].encode())])

        imap.uid.side_effect = uid
        settings = {**self.settings,'BD_IMAP_USER':'sender@example.invalid','BD_IMAP_PASS':'fixture',
                    'BD_IMAP_SSL':'true','BD_IMAP_PORT':'993','BD_IMAP_HOST':'imap.example.invalid'}
        result = template_qa.check_delivery(self.store,settings,{'message_id':message_id})
        self.assertEqual((result['sent_confirmed'],result['reply_message_id']),(1,'<reply@example.invalid>'))
        self.assertTrue(all(call.kwargs.get('readonly') for call in imap.select.call_args_list))
        self.assertEqual(template_qa.qa_state(self.store,self.inventory,settings)['delivery'],result)
        self.smtp.data.assert_called_once()

    def test_tencent_alias_requires_a_matching_sent_copy(self):
        sent = self.send()
        message_id = sent['message_id']
        alias = '<0123456789ABCDEF+' + message_id[1:]
        settings = {**self.settings,'BD_IMAP_USER':'sender@example.invalid','BD_IMAP_PASS':'fixture',
                    'BD_IMAP_SSL':'true','BD_IMAP_PORT':'993','BD_IMAP_HOST':'imap.exmail.qq.com'}
        imap = self.enterContext(patch.object(template_qa.imaplib,'IMAP4_SSL')).return_value
        imap.select.return_value = ('OK',[b'3'])
        sent_sender = 'other@example.invalid'

        def uid(command, arg, *parts):
            if command == 'SEARCH':
                if parts[0] == 'TO':
                    return 'OK',[b'1']
                return 'OK',[b'2' if parts[2] == '"' + alias + '"' else b'']
            if arg == b'1':
                header = (f'Message-ID: {alias}\r\nFrom: {sent_sender}\r\n'
                          'To: qa@example.invalid\r\nSubject: QA Example Toy Store\r\n')
            else:
                header = (f'Message-ID: <reply@example.invalid>\r\nReferences: {alias}\r\n'
                          'From: qa@example.invalid\r\n')
            return 'OK',[(b'header',header.encode())]

        imap.uid.side_effect = uid
        checked = template_qa.check_delivery(self.store,settings,{'message_id':message_id})
        self.assertEqual((checked['sent_confirmed'],checked['reply_message_id']),(0,None))
        sent_sender = 'sender@example.invalid'
        checked = template_qa.check_delivery(self.store,settings,{'message_id':message_id})
        self.assertEqual((checked['sent_confirmed'],checked['server_message_id'],checked['reply_message_id']),
                         (1,alias,'<reply@example.invalid>'))
        self.smtp.data.assert_called_once()

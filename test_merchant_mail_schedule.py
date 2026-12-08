from contextlib import closing
from email import policy
from email.parser import BytesParser
import json
from pathlib import Path
import smtplib
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

from development.local_dashboard_v3_candidate import template_qa, templates
from inventory_source.mail_account import PROFILE
from inventory_tasks import InventoryTasks
from mail_preview import MailPreview
from merchant_enrichment import assess
from merchant_mail_plans import prepare_internal, TEST_RECIPIENT, TEST_MERCHANT
from merchant_mail_schedule import GRACE_SECONDS, RECONTACT_SECONDS, VERIFIED_MAPS_LEAD, Schedule, now, stamp, wall_time


class MerchantMailScheduleTests(unittest.TestCase):
    def setUp(self):
        self.root=Path(self.enterContext(TemporaryDirectory()))
        tasks=InventoryTasks(self.root/'inventory',live=True)
        self.mail=MailPreview(tasks.path,store=self.root/'store')
        self.settings={**PROFILE,'BD_SMTP_PASS':'fixture','BD_IMAP_PASS':'fixture','BD_TEST_MODE':'false'}
        self.scheduler=Schedule(self.mail,lambda:self.settings)
        templates.save_mailing_address(self.mail.store,{'address':'42 Fixture Road\nTaipei, Taiwan','confirmed':True})
        self.datetime=wall_time('2026-12-05T10:30','America/Los_Angeles','')
        self.clock=self.enterContext(patch('merchant_mail_schedule.now',return_value=self.datetime-4*3600))
        self.smtp_factory=self.enterContext(patch.object(template_qa.smtplib,'SMTP_SSL'))
        self.smtp=self.smtp_factory.return_value
        self.smtp.mail.return_value=(250,b'ok')
        self.smtp.rcpt.return_value=(250,b'ok')
        self.smtp.data.return_value=(250,b'accepted')
        schema=Path(__file__).parent/'inventory_source'/'schema.sql'
        self.assertTrue(schema.is_file())
        with closing(self.mail.connect()) as db, db:
            db.execute("INSERT INTO system_config(key,value) VALUES('standing_authorization','true')")

    def merchant(self, merchant, lead, recipient, zone='America/Los_Angeles'):
        with closing(self.mail.connect()) as db, db:
            db.execute('''INSERT INTO leads(id,store_name,email,state,status,manual_verified_at,manual_email_source_url,
              recipient_timezone,timezone_status) VALUES(?, ?, ?, 'WA', 'approved_manual_send','evidence-date','https://example.invalid',?,'RESOLVED')''',
              (lead,'Shop '+str(merchant),recipient,zone))
            db.execute('''INSERT INTO retail_city_queue(id,city,state,priority,timezone) VALUES (?,?,'WA',1,?)''',
                       (merchant,'City '+str(merchant),zone))
            db.execute('''INSERT INTO lead_discovery_results(id,active_city_id,business_name,provider,place_id,
                        linked_lead_id,discovered_at,last_seen_at)
                VALUES(?,?,?,'mock',?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)''',(merchant,merchant,'Shop '+str(merchant),str(merchant),lead))
        entry = dict(merchant_id=merchant,to=recipient,merchant='Shop '+str(merchant),city='City '+str(merchant),version=1,
                    template='test-template@1',template_id='test-template',generated_at='2026-12-01T00:00:00+00:00',
                    asset_ids=[],subject='Frozen subject',body='Frozen text',html='<p>Frozen HTML</p>')
        return templates.freeze_customer_address(self.mail.store,entry,{'state':'WA'})

    def plan(self, *entries):
        key=str(uuid4())
        with closing(self.mail.connect()) as db, db:
            db.execute('INSERT INTO dashboard_mail_preview(id,selection,entries) VALUES(?,?,?)',
                       (key,'[]',json.dumps(entries)))
        return key

    def request(self, key, revision=0, **options):
        return {**dict(id=key,revision=revision,mode='later',when='2026-12-05T10:30',
                       fold='',zones={},local_zone='Asia/Taipei'),**options}

    def confirm(self, data):
        approval=self.scheduler.review(data)['approval']
        return approval,self.scheduler.confirm(data,approval)

    def verified_map_draft(self):
        entry = self.merchant(1,21,'harborquillbooks@gmail.com')
        entry.update(merchant='Harbor Quill Books',city='Omak')
        website = 'https://harborquillbooks.com/'
        address = '123 Main St, Omak, WA'
        phone = '509-555-0154'
        with closing(self.mail.connect()) as db, db:
            db.execute('DELETE FROM leads WHERE id=21')
            db.execute("UPDATE retail_city_queue SET city='Omak' WHERE id=1")
            db.execute('''UPDATE lead_discovery_results SET linked_lead_id=NULL,business_name=?,website=?,
                country='US',city='Omak',state='WA',formatted_address=?,phone=?,primary_type='Book store',
                validation_status='email_extraction_pending',provider='browser_maps',provider_result_id='verified-map-id',
                raw_payload_json=? WHERE id=1''',(entry['merchant'],website,address,phone,
                json.dumps(dict(source_url_verified=True,city_match='matched'))))
        result = assess(dict(business_name=entry['merchant'],city='Omak',formatted_address=address,phone=phone),
            {'pages':[{'url':website,'text':f"Harbor Quill Books, Omak. Email {entry['to']}"}]})
        self.assertEqual(result['state'],'complete')
        item = dict(state=result['state'],result=result)
        self.scheduler.enrichment = SimpleNamespace(snapshot=lambda *,merchant_id: {'items':[item]})
        return self.request(self.plan(entry)), entry, item

    def test_map_evidence_creates_one_lead_without_confirming_or_sending(self):
        data, entry, item = self.verified_map_draft()
        self.settings['BD_TEST_MODE'] = 'true'
        first = self.scheduler.review(data)
        self.assertIn('正式发送授权',first['gate'])
        self.assertEqual(first['entries'][0]['recipient'],entry['to'])
        self.assertEqual(self.scheduler.review(data)['approval'],first['approval'])
        with self.assertRaisesRegex(ValueError,'正式发送授权'):
            self.scheduler.confirm(data,first['approval'])
        with closing(self.mail.connect()) as db:
            lead, = db.execute('SELECT id,send_eligibility,auto_sendable,manual_sendable FROM leads').fetchall()
            self.assertEqual(tuple(lead)[1:],(VERIFIED_MAPS_LEAD,0,0))
            self.assertEqual(db.execute('SELECT linked_lead_id FROM lead_discovery_results WHERE id=1').fetchone()[0],lead['id'])

            self.assertEqual(db.execute('SELECT count(*) FROM dashboard_mail_dispatch').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM send_log').fetchone()[0],0)
        self.settings['BD_TEST_MODE'] = 'false'
        self.scheduler.confirm(data,first['approval'])
        item['result']['retained_verified_result'] = True
        self.clock.return_value = self.datetime
        self.scheduler.tick()
        self.assertEqual(self.scheduler.records(1)[0]['state'],'blocked')
        self.smtp_factory.assert_not_called()

    def test_maps_verified_retail_label_does_not_require_name_keywords(self):
        _, entry, item = self.verified_map_draft()
        name = 'Hidden Gem Fixture'
        item['result']['matched_business_name'] = name
        with closing(self.mail.connect()) as db:
            db.execute("UPDATE lead_discovery_results SET business_name=?,primary_type='Souvenir store' WHERE id=1", (name,))
            self.assertEqual(self.scheduler._verified_candidate(db,1,entry['to'])['store_name'],name)
            db.execute('UPDATE lead_discovery_results SET raw_payload_json=? WHERE id=1',
                       (json.dumps(dict(source_url_verified=True,city_match='matched',types=['restaurant'])),))
            with self.assertRaisesRegex(ValueError,'目标行业'):
                self.scheduler._verified_candidate(db,1,entry['to'])

    def test_saved_map_evidence_can_confirm_but_not_replace_edited_contact(self):
        _, entry, _ = self.verified_map_draft()
        from merchant_workspace import with_public_contact
        item = self.scheduler.enrichment.snapshot(merchant_id=1)['items'][0]
        with closing(self.mail.connect()) as db:
            contact = self.mail.contact(db,1)
        saved = {**contact,'version':2,'email':entry['to'].upper(),'notes':'manual note','enrichment':item}
        projected = with_public_contact(saved)
        self.assertTrue(projected['public_email_saved'])
        self.assertEqual((projected['email'],projected['website'],projected['notes']),
                         (saved['email'],saved['website'],saved['notes']))
        for change in ({'email':'other@example.invalid'}, {'website':'https://other.example.invalid/'},
                       {'email':''}, {'phone':'509-555-9999'}):
            with self.subTest(change=change):
                changed = {**saved,**change}
                self.assertEqual(with_public_contact(changed),changed)

    def test_mailing_address_placeholder_blocks_review_and_existing_schedule(self):
        entry = self.merchant(1,21,'shop@example.invalid')
        marker = 'REPLACE_WITH_VERIFIED_COMPANY_MAILING_ADDRESS'
        for changes in ({'body':marker}, {'html':'<p>REPLACE_WITH_VERIFIED_<b>COMPANY_MAILING_ADDRESS</b></p>'}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError,'公司实际邮寄地址'):
                self.scheduler.review(self.request(self.plan({**entry, **changes})))
        key = self.plan(entry)
        self.confirm(self.request(key))
        with closing(self.mail.connect()) as db, db:
            db.execute("UPDATE dashboard_mail_dispatch SET snapshot=json_set(snapshot,'$.body',?) WHERE plan_id=?",
                       (marker,key))
        self.clock.return_value = self.datetime
        self.scheduler.tick()
        with closing(self.mail.connect()) as db:
            state, reason = db.execute('SELECT status,reason FROM dashboard_mail_dispatch WHERE plan_id=?',(key,)).fetchone()
        self.assertEqual(state,'blocked')
        self.assertIn('公司实际邮寄地址',reason)
        self.smtp_factory.assert_not_called()

    def test_address_cleared_or_changed_after_confirmation_blocks_smtp(self):
        for merchant,address,expected in [(1,'','尚未配置'),(2,'54 Different Road\nTaipei, Taiwan','重新生成')]:
            with self.subTest(address=address):
                entry=self.merchant(merchant,merchant+20,f'shop{merchant}@example.invalid')
                key=self.plan(entry)
                self.confirm(self.request(key))
                templates.save_mailing_address(self.mail.store,{'address':address,'confirmed':True})
                self.clock.return_value=self.datetime
                self.scheduler.tick()
                with closing(self.mail.connect()) as db:
                    state, reason, snapshot = db.execute(
                        'SELECT status,reason,snapshot FROM dashboard_mail_dispatch WHERE plan_id=?',(key,)).fetchone()
                self.assertEqual(state,'blocked')
                self.assertIn(expected,reason)
                self.assertEqual(json.loads(snapshot),entry)
                templates.save_mailing_address(self.mail.store,{'address':'42 Fixture Road\nTaipei, Taiwan','confirmed':True})
                self.clock.return_value=self.datetime-4*3600
        self.smtp_factory.assert_not_called()

    def test_email_alone_suppression_and_conflicting_history_cannot_link(self):
        data, entry, item = self.verified_map_draft()
        with closing(self.mail.connect()) as db, db:
            db.execute("INSERT INTO dashboard_contact VALUES(1,?,'','','1')",(entry['to'],))
        with self.assertRaisesRegex(ValueError,'官网邮箱证据'):
            self.scheduler.review(data)
        with closing(self.mail.connect()) as db, db:
            db.execute('DELETE FROM dashboard_contact WHERE merchant=1')
            db.execute("INSERT INTO suppression_list(email,reason) VALUES(?,'unsubscribed')",(entry['to'],))
        with self.assertRaisesRegex(ValueError,'退订'):
            self.scheduler.review(data)
        with closing(self.mail.connect()) as db, db:
            db.execute('DELETE FROM suppression_list WHERE email=?',(entry['to'],))
            db.execute('''INSERT INTO leads(store_name,city,state,official_website,formatted_address,email) VALUES
                ('Harbor Quill Books','Omak','WA','https://harborquillbooks.com/','123 Main St, Omak, WA',
                 'other@harborquillbooks.com')''')
        with self.assertRaisesRegex(ValueError,'冲突'):
            self.scheduler.review(data)
        with closing(self.mail.connect()) as db:
            self.assertIsNone(db.execute('SELECT linked_lead_id FROM lead_discovery_results WHERE id=1').fetchone()[0])
            self.assertEqual(db.execute('SELECT count(*) FROM leads').fetchone()[0],1)
        self.smtp_factory.assert_not_called()

    def test_recontact_cooldown_and_protections(self):
        entry = self.merchant(1,21,'shop@example.com')
        with closing(self.mail.connect()) as db, db:
            db.execute("INSERT INTO send_log(lead_id,email,status,sent_at) VALUES(21,?,'sent',?)",
                       (entry['to'],stamp(self.clock.return_value-RECONTACT_SECONDS+1)))
            with self.assertRaisesRegex(ValueError,'未满 60 天'):
                self.scheduler._customer(db,1,entry['to'],'new-plan')
            db.execute('UPDATE send_log SET sent_at=?',(stamp(self.clock.return_value-RECONTACT_SECONDS),))
            self.assertEqual(self.scheduler._customer(db,1,entry['to'],'new-plan')['id'],21)
            db.execute("INSERT INTO reply_log(lead_id,email) VALUES(21,?)",(entry['to'],))
            with self.assertRaisesRegex(ValueError,'已有客户回复'):
                self.scheduler._customer(db,1,entry['to'],'new-plan')
            db.execute('DELETE FROM reply_log')
            db.execute('INSERT INTO suppression_list(email) VALUES(?)',(entry['to'],))
            with self.assertRaisesRegex(ValueError,'禁联'):
                self.scheduler._customer(db,1,entry['to'],'new-plan')

    def test_timezone_gap_overlap_and_crossing_date(self):
        with self.assertRaisesRegex(ValueError,'不存在'):
            wall_time('2026-03-08T02:10','America/New_York','')
        with self.assertRaisesRegex(ValueError,'出现两次'):
            wall_time('2026-11-01T01:30','America/New_York','')
        first=wall_time('2026-11-01T01:30','America/New_York','0')
        second=wall_time('2026-11-01T01:30','America/New_York','1')
        self.assertEqual(second-first,3600)
        self.assertEqual(stamp(self.datetime,'Asia/Taipei'),'2026-12-06T02:30:00+08:00')

    def test_upgrade_preserves_previously_confirmed_entries(self):
        key = self.plan(self.merchant(1, 61, 'shop@example.com'))
        approval, _ = self.confirm(self.request(key))
        with closing(self.mail.connect()) as db, db:
            db.execute('ALTER TABLE dashboard_mail_dispatch DROP COLUMN approval')
            db.execute('ALTER TABLE dashboard_mail_dispatch DROP COLUMN mailbox_checked_at')
        Schedule(self.mail, lambda: self.settings)
        Schedule(self.mail, lambda: self.settings)
        with closing(self.mail.connect()) as db:
            row = db.execute('''SELECT approval, mailbox_checked_at, status FROM dashboard_mail_dispatch
                                WHERE plan_id=?''', (key,)).fetchone()
        self.assertEqual(tuple(row), (approval, None, 'scheduled'))

    def test_batch_approval_frozen_snapshot_pause_restart_and_actual_backend(self):
        first=self.merchant(1,21,'one@example.invalid')
        second=self.merchant(2,32,'two@example.invalid','America/New_York')
        key=self.plan(first,second)
        data=self.request(key)
        preview=self.scheduler.review(data)
        self.assertNotEqual(preview['entries'][0]['local_time'],preview['entries'][1]['local_time'])
        approval,receipt=self.confirm(data)
        self.assertEqual(receipt['revision'],1)
        self.assertTrue(self.scheduler.confirm(data,approval)['replayed'])
        first['body']='Changed after confirmation'
        with closing(self.mail.connect()) as db, db:
            db.execute('UPDATE dashboard_mail_preview SET entries=? WHERE id=?',(json.dumps([first,second]),key))
        restart=Schedule(self.mail,lambda:self.settings)
        restart.control(True)
        self.clock.return_value=wall_time('2026-12-05T10:30','America/New_York','')
        restart.tick()
        self.smtp_factory.assert_not_called()
        restart.control(False)
        restart.tick()
        self.smtp.rcpt.assert_called_once_with('two@example.invalid')
        self.clock.return_value=self.datetime
        restart.tick()
        restart.tick()
        self.assertEqual(self.smtp.data.call_count,2)
        message=BytesParser(policy=policy.default).parsebytes(self.smtp.data.call_args.args[0])
        self.assertEqual(message['To'],'one@example.invalid')
        self.assertEqual(message.get_body(('plain',)).get_content().strip().splitlines(),
                         ['Frozen text','','Company mailing address:','42 Fixture Road','Taipei, Taiwan'])
        self.assertIn('Taipei, Taiwan',message.get_body(('html',)).get_content())
        with closing(self.mail.connect()) as db:
            lead,address,version,authorization=db.execute('SELECT lead_id,email,template_id,authorization_id FROM send_log WHERE lead_id=21').fetchone()
        self.assertEqual((lead,address,version,authorization),(21,'one@example.invalid','test-template@1',approval))

    def test_cancel_retime_and_expired_plan(self):
        key=self.plan(self.merchant(1,21,'one@example.invalid'))
        self.confirm(self.request(key))
        stale=self.request(key,1,when='2026-12-05T11:00')
        approval=self.scheduler.review(stale)['approval']
        self.assertEqual(self.scheduler.cancel(key,1)['cancelled'],1)
        with self.assertRaisesRegex(ValueError,'计划已改变'):
            self.scheduler.confirm(stale,approval)
        self.confirm(self.request(key,2,when='2026-12-05T11:00'))
        self.clock.return_value=self.datetime+30*60+GRACE_SECONDS+1
        Schedule(self.mail,lambda:self.settings).tick()
        self.assertEqual(self.scheduler.records(1)[0]['state'],'missed')
        self.smtp_factory.assert_not_called()

    def test_unknown_is_never_replayed_and_sent_copy_reconciles_once(self):
        key=self.plan(self.merchant(1,21,'one@example.invalid'))
        self.confirm(self.request(key))
        self.clock.return_value=self.datetime
        self.smtp.data.side_effect=smtplib.SMTPServerDisconnected('after DATA')
        self.scheduler.tick()
        restart=Schedule(self.mail,lambda:self.settings)
        self.clock.return_value+=240
        restart.tick()
        record=restart.records(1)[0]
        self.assertEqual(record['state'],'unknown')
        self.smtp.data.assert_called_once()
        imap=self.enterContext(patch('merchant_mail_schedule.imaplib.IMAP4_SSL')).return_value
        imap.select.return_value=('OK',[b'1'])
        alias='<0123456789ABCDEF+'+record['message_id'][1:]
        reply=(f'Message-ID: <reply@example.invalid>\r\nFrom: one@example.invalid\r\nIn-Reply-To: {alias}\r\n'
               'Subject: Re: Frozen subject\r\n').encode()
        sent=(f'Message-ID: {alias}\r\nFrom: {PROFILE["BD_FROM_EMAIL"]}\r\nTo: one@example.invalid\r\n'
              'Subject: Frozen subject\r\n').encode()
        def uid(command,arg,*parts):
            if command=='SEARCH':
                return 'OK',[b'1' if parts[0]=='TO' else b'2']
            return 'OK',[(b'1',sent if arg==b'1' else reply if 'HEADER' in parts[0] else b'Content-Type: text/plain\r\n\r\nReply body')]
        imap.uid.side_effect=uid
        for _ in range(2):
            restart.refresh(1,self.settings)
        messages=restart.correspondence(1,{'messages':[],'mail_status':''})['messages']
        self.assertEqual(len(messages[0]['replies']),1)
        self.assertEqual(messages[0]['replies'][0]['body'],'Reply body')
        with closing(self.mail.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM send_log').fetchone()[0],1)
        self.smtp.data.assert_called_once()

    def test_customer_mode_gate_and_suppression_rechecked(self):
        key=self.plan(self.merchant(1,21,'one@example.invalid'))
        self.settings['BD_TEST_MODE']='true'
        data=self.request(key)
        preview=self.scheduler.review(data)
        self.assertIn('正式',preview['gate'])
        with self.assertRaises(ValueError):
            self.scheduler.confirm(data,preview['approval'])
        self.settings['BD_TEST_MODE']='false'
        self.confirm(data)
        with closing(self.mail.connect()) as db,db:
            db.execute("INSERT INTO suppression_list(email) VALUES('ONE@example.invalid')")
        self.clock.return_value=self.datetime
        self.scheduler.tick()
        self.assertEqual(self.scheduler.records(1)[0]['state'],'blocked')
        self.smtp_factory.assert_not_called()

    def test_internal_schedule_uses_same_real_smtp_dedup_and_requires_explicit_zone(self):
        self.settings['BD_TEST_MODE']='true'
        templates.save(self.mail.store,{'revision':0,'subject':'QA scheduled','text':'Body','html':'<p>Body</p>'})
        key=prepare_internal(self.mail,1)['id']
        data=self.request(key)
        with self.assertRaisesRegex(ValueError,'手动选择'):
            self.scheduler.review(data)
        self.confirm({**data,'zones':{TEST_MERCHANT:'America/Los_Angeles'}})
        request = {'version':1,'recipient':TEST_RECIPIENT,'confirmed':True}
        with self.assertRaisesRegex(ValueError,'已有定时计划'):
            template_qa.send_internal(self.mail.store,self.mail.path,self.settings,request)
        self.smtp_factory.assert_not_called()
        self.clock.return_value=self.datetime
        self.scheduler.tick()
        self.smtp.rcpt.assert_called_once_with(TEST_RECIPIENT)
        shared=template_qa.send_internal(self.mail.store,self.mail.path,self.settings,request)
        self.assertTrue(shared['replayed'])
        self.smtp.data.assert_called_once()

    def test_internal_test_does_not_send_after_its_authorized_minute(self):
        self.settings['BD_TEST_MODE']='true'
        templates.save(self.mail.store,{'revision':0,'subject':'QA scheduled','text':'Body','html':'<p>Body</p>'})
        key = prepare_internal(self.mail,1)['id']
        self.confirm(self.request(key,zones={TEST_MERCHANT:'America/Los_Angeles'}))
        self.clock.return_value = self.datetime + 60
        self.scheduler.tick()
        [record] = self.scheduler.records(TEST_MERCHANT)
        self.assertEqual(record['state'],'missed')
        self.smtp_factory.assert_not_called()

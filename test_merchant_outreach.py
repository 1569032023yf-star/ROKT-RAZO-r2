from collections import Counter
from contextlib import closing
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from development.local_dashboard_v3_candidate import template_qa, templates
from inventory_source.mail_account import PROFILE
from inventory_tasks import InventoryTasks
from mail_preview import MailPreview
from merchant_mail_schedule import Schedule, GRACE_SECONDS, stamp, wall_time
from merchant_outreach import Outreach, slot


class OutreachTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        tasks = InventoryTasks(root/'inventory',live=True)
        self.mail = MailPreview(tasks.path,store=root/'dashboard')
        self.settings = {**PROFILE,'BD_SMTP_PASS':'fixture','BD_IMAP_PASS':'fixture','BD_TEST_MODE':'false'}
        self.scheduler = Schedule(self.mail,lambda:self.settings)
        self.rows = []
        self.activity = self.scheduler.outreach = Outreach(self.scheduler,lambda:self.rows)
        self.moment = wall_time('2026-12-04T12:00','Asia/Taipei','')
        for module in ('merchant_outreach','merchant_mail_schedule'):
            self.enterContext(patch(module+'.now',side_effect=lambda:self.moment))
        self.publish('Frozen',1)

    def publish(self,subject,version):
        templates.save(self.mail.store,{'revision':version-1,'subject':subject,
                                        'html':'<p>Hello {{merchant_name}}</p>','text':'Hello {{merchant_name}}'})
        templates.publish(self.mail.store,{'version':version,'expected':version-1 or None})

    def add(self,index,*,city='Omak',state='WA',tz='America/Los_Angeles',email=None):
        email = email or f'book{index}@example.invalid'
        name = f'Bookstore {index:03}'
        with closing(self.mail.connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO retail_city_queue(id,city,state,priority,timezone) VALUES(?,?,?,?,?)",
                       (index,city,state,1,tz))
            city_id=db.execute('SELECT id FROM retail_city_queue WHERE city=? AND state=?',(city,state)).fetchone()[0]
            db.execute("""INSERT INTO leads(id,store_name,email,status,manual_verified_at,manual_email_source_url,
                         recipient_timezone,timezone_status) VALUES(?,?,?,'approved_manual_send','fixture',
                         'https://example.invalid',?,'RESOLVED')""",(index,name,email,tz))
            db.execute("""INSERT INTO lead_discovery_results(id,active_city_id,business_name,provider,place_id,
                        linked_lead_id,discovered_at,last_seen_at) VALUES(?,?,?,'test',?,?,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""",
                       (index,city_id,name,str(index),index))
            db.execute("INSERT INTO dashboard_contact VALUES(?,?,'https://example.invalid','','1')",(index,email))
            row = self.mail.contact(db,index)
        self.rows.append({**row,'primary_type':'Book store'})

    def rules(self,**updates):
        return {**dict(scope={'industry':'book'},version=1,product='Fixture',total=60,daily=40,
                       start='2026-12-07',end='2026-12-18',local_time='10:00',account_zone='Asia/Taipei',
                       include_new=False),**updates}

    def dispatch(self):
        with closing(self.mail.connect()) as db:
            return [dict(row) for row in db.execute('SELECT * FROM dashboard_mail_dispatch ORDER BY due')]

    def authorize_fixture(self):
        with closing(self.mail.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO system_config(key,value) VALUES('standing_authorization','true')")
        self.scheduler.control(False)

    def test_activity_preview_rejects_unfilled_mailing_address(self):
        self.add(1)
        templates.save(self.mail.store,{'revision':1,'subject':'Test','text':'Hello',
            'html':'<p>REPLACE_WITH_VERIFIED_COMPANY_MAILING_ADDRESS</p>'})
        templates.publish(self.mail.store,{'version':2,'expected':1})
        with self.assertRaisesRegex(ValueError,'公司实际邮寄地址'):
            self.activity.review(self.rules(version=2))
        self.assertFalse(self.dispatch())

    def test_snapshot_crosses_pages_and_one_confirmation_creates_frozen_batches(self):
        for index in range(1,50):
            self.add(index)
        self.add(50,email='book1@example.invalid')
        with closing(self.mail.connect()) as db, db:
            db.execute("INSERT INTO suppression_list(email,reason) VALUES('book49@example.invalid','unsubscribed')")
        first = self.activity.selection({'index':1,'count':15,'scope':{'state':'WA','filter':'email'}})
        self.assertEqual([r['id'] for r in first['rows']],list(range(1,16)))
        self.assertEqual(first['total'],48)
        self.assertEqual(sum(first['rejected'].values()),2)
        self.rows.reverse()
        next_range = self.activity.selection({'index':16,'count':15,'id':first['id']})
        self.assertEqual([r['id'] for r in next_range['rows']],list(range(16,31)))
        review = self.activity.review(self.rules())
        self.assertEqual(len(review['entries']),48)
        self.assertIn('正式发送授权',review['gate'])
        self.assertFalse(self.dispatch())
        self.publish('Edited',2)
        self.assertEqual(self.activity.confirm(review['id'])['scheduled'],48)
        self.assertTrue(self.activity.confirm(review['id'])['replayed'])
        rows = self.dispatch()
        self.assertEqual(sorted(Counter(r['plan_id'] for r in rows).values()),[8,40])
        self.assertEqual(len({r['recipient'] for r in rows}),48)
        self.assertTrue(all(json.loads(r['snapshot'])['subject']=='Frozen' for r in rows))
        self.assertEqual(sorted(Counter(stamp(r['due'],'Asia/Taipei')[:10] for r in rows).values()),[8,40])
        self.moment = rows[0]['due']
        with patch.object(template_qa,'deliver_smtp') as smtp:
            self.scheduler.tick()
            smtp.assert_not_called()

    def test_durable_execution_pause_risk_and_followup(self):
        for index in range(1,5):
            self.add(index)
        self.authorize_fixture()
        receipt = self.activity.review(self.rules())
        key = self.activity.confirm(receipt['id'])['id']
        self.activity.control(key,'pause')
        rows = self.dispatch()
        self.moment = rows[0]['due']
        self.scheduler = Schedule(self.mail,lambda:self.settings)
        self.activity = self.scheduler.outreach = Outreach(self.scheduler,lambda:self.rows)
        def deliver(settings,recipient,raw,allow):
            self.assertTrue(allow())
            self.assertIn(b'Frozen',raw)
            return ('unknown',None) if recipient=='book2@example.invalid' else ('accepted',250)
        with patch.object(template_qa,'deliver_smtp',side_effect=deliver) as smtp:
            self.scheduler.tick()
            smtp.assert_not_called()
            self.activity.control(key,'resume')
            self.scheduler.tick()
            self.moment = rows[1]['due']
            self.scheduler.tick()
            self.moment = rows[2]['due']
            self.scheduler.tick()
            self.assertEqual(smtp.call_count,2)
        self.assertEqual(self.activity.list()[0]['status'],'paused')
        with self.assertRaisesRegex(ValueError,'未核对'):
            self.activity.control(key,'resume')
        first,unknown,*_ = self.dispatch()
        self.assertEqual(unknown['status'],'unknown')
        sent=(f"Message-ID: {first['message_id']}\r\nFrom: {PROFILE['BD_FROM_EMAIL']}\r\n"
              f"To: {first['recipient']}\r\nSubject: Frozen\r\n").encode()
        reply=(f"Message-ID: <fixture-reply@example.invalid>\r\nFrom: {first['recipient']}\r\n"
               f"In-Reply-To: {first['message_id']}\r\nSubject: Re: Frozen\r\n").encode()
        with patch('merchant_mail_schedule.imaplib.IMAP4_SSL') as imap_factory:
            imap=imap_factory.return_value
            imap.select.return_value=('OK',[b'1'])
            def uid(command,arg,*parts):
                if command=='SEARCH':
                    return 'OK',[b'1' if parts[0]=='TO' else b'2']
                content=sent if arg==b'1' else reply if 'HEADER' in parts[0] else b'Content-Type: text/plain\r\n\r\nFixture reply'
                return 'OK',[(arg,content)]
            imap.uid.side_effect=uid
            for _ in range(2):
                self.scheduler.refresh(1,self.settings)
        summary=self.activity.list()[0]
        self.assertEqual(summary['replies'],1)
        self.assertEqual(summary['followup'][0]['id'],'1')
        correspondence=self.scheduler.correspondence(1,{'messages':[],'mail_status':''})
        self.assertEqual(correspondence['messages'][0]['replies'][0]['body'],'Fixture reply')
        self.activity.followup(key,'1',1)
        self.assertEqual(self.activity.list()[0]['followup'],[])
        self.activity.control(key,'cancel')
        self.assertEqual([r['status'] for r in self.dispatch()],['accepted','unknown','cancelled','cancelled'])

    def test_optional_admission_and_missed_time(self):
        self.add(1)
        self.authorize_fixture()
        review = self.activity.review(self.rules(total=2,include_new=True,scope={'state':'WA'}))
        key = self.activity.confirm(review['id'])['id']
        self.add(2)
        self.add(3,state='NY',city='New York',tz='America/New_York')
        self.moment += 601
        self.activity.scan(self.moment)
        self.activity.scan(self.moment)
        rows=self.dispatch()
        self.assertEqual([r['merchant'] for r in rows],['1','2'])
        self.moment=rows[-1]['due']+GRACE_SECONDS+1
        with patch.object(template_qa,'deliver_smtp') as smtp:
            self.scheduler.tick()
            smtp.assert_not_called()
        self.assertEqual(self.activity.list()[0]['counts'],{'missed':2})
        self.assertIsNone(self.activity.list()[0]['next_due'])
        self.assertEqual(self.activity.list()[0]['id'],key)

    def test_rechecks_opt_out_and_pauses_after_provider_refusals(self):
        for index in range(1,6):
            self.add(index)
        self.authorize_fixture()
        review=self.activity.review(self.rules())
        self.activity.confirm(review['id'])
        with closing(self.mail.connect()) as db, db:
            db.execute("INSERT INTO suppression_list(email,reason) VALUES('book1@example.invalid','unsubscribed')")
        with patch.object(template_qa,'deliver_smtp',return_value=('rejected',550)) as smtp:
            for row in self.dispatch():
                self.moment=row['due']
                self.scheduler.tick()
        self.assertEqual(smtp.call_count,3)
        activity=self.activity.list()[0]
        self.assertEqual(activity['status'],'paused')
        self.assertEqual(activity['counts'],{'blocked':1,'rejected':3,'scheduled':1})

    def test_local_business_time_spans_dst(self):
        rules=self.rules(start='2026-03-06',end='2026-03-10',daily=1,account_zone='America/New_York')
        clock=wall_time('2026-03-06T08:00','America/New_York','')
        first,first_day=slot(rules,'America/New_York',clock,[],Counter())
        second,_=slot(rules,'America/New_York',clock,[first],Counter({first_day:1}))
        self.assertEqual(stamp(first,'America/New_York'),'2026-03-06T10:00:00-05:00')
        self.assertEqual(stamp(second,'America/New_York'),'2026-03-09T10:00:00-04:00')

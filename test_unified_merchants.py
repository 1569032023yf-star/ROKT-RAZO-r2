from contextlib import closing
from datetime import date, timedelta
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch
from uuid import uuid4

from inventory_tasks import InventoryTasks
from development.local_dashboard_v3_candidate import templates
from maps_workflow import MapsWorkflow, STARTUP_PAUSE
from merchant_enrichment import MerchantEnrichment
from merchant_workspace import ARCHIVE_NAME, MerchantWorkspace, index_archive
from preview import Dashboard, offline, preview_handler


HISTORICAL = 'observation:' + '1'*64
VERSION = 'observation:' + '2'*64
AMBIGUOUS = 'observation:' + '3'*64
ORPHAN_VERSION = 'observation:' + '4'*64
HISTORICAL_EMAIL = 'hello@forestquillbooks.com'
CURRENT_EMAIL = 'hello@harborquillbooks.com'


class UnifiedMerchantsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.tasks = InventoryTasks(self.root/'seattle-licenses',live=True)
        self.dashboard = Dashboard(store=self.root/'live-dashboard',db=self.tasks.path,reader=offline)
        self.enrichment = MerchantEnrichment(self.tasks.path,self.root/'merchant-enrichment.sqlite3')
        self.maps = MapsWorkflow(self.tasks,self.enrichment)
        self.maps.pause_file.write_text(STARTUP_PAUSE,encoding='utf-8')
        self.handler = preview_handler(self.dashboard,self.tasks,self.enrichment,self.maps)
        # An isolated handler runs without worker threads and cannot load real mail settings.
        self.dashboard.template_qa_settings = self.root/'missing.env'
        self.enterContext(patch('preview.template_qa.settings_from',return_value={}))
        self.scheduler = self.dashboard.mail_scheduler
        self.mail = self.scheduler.mail
        templates.save_mailing_address(self.mail.store,{'address':'42 Fixture Road\nTaipei, Taiwan','confirmed':True})
        self.workspace = MerchantWorkspace(self.mail,self.root/ARCHIVE_NAME)
        with closing(self.mail.connect()) as db, db:
            db.execute("INSERT INTO system_config(key,value) VALUES('standing_authorization','false')")
            db.execute("INSERT INTO retail_city_queue(id,city,state,priority,timezone) VALUES(1,'Omak','WA',1,'America/Los_Angeles')")
            db.execute("""INSERT INTO leads(id,store_name,email,state,status,manual_verified_at,manual_email_source_url)
                          VALUES(21,'Harbor Quill Books',?,'WA','approved_manual_send','verified','https://harborquillbooks.com')""",
                       (CURRENT_EMAIL,))
            db.execute("""INSERT INTO lead_discovery_results(id,active_city_id,business_name,provider,place_id,
                          linked_lead_id,discovered_at,last_seen_at) VALUES(1,1,'Harbor Quill Books','test','1',21,
                          CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
            db.execute("INSERT INTO dashboard_contact VALUES(1,?,'https://harborquillbooks.com','','1')",
                       (CURRENT_EMAIL,))
        self.raw = {'store_name':'Forest Quill Books','store_type':'bookstore','city':'Omak','state':'WA',
                    'formatted_address':'51 Main St, Omak, WA','phone':'5095550123','email':HISTORICAL_EMAIL,
                    'official_website':'https://forestquillbooks.com','evidence_url':'https://forestquillbooks.com/contact',
                    'evidence_snippet':'Forest Quill Books, Omak. '+HISTORICAL_EMAIL,
                    'email_source_type':'official_page_visible','email_verified_on_official_site':1,
                    'status':'new','confidence_score':'A','auto_sendable':1,'id':1}
        versions = {HISTORICAL:self.raw, VERSION:{**self.raw,'notes':'first version'},
                    AMBIGUOUS:{**self.raw,'store_name':'Unknown Quill Books','formatted_address':'',
                               'email':'unknown@example.com'},
                    ORPHAN_VERSION:{**self.raw,'formatted_address':'','notes':'explicitly linked source'}}
        with closing(sqlite3.connect(self.workspace.archive)) as db, db:
            db.executescript("""CREATE TABLE records(record_id TEXT PRIMARY KEY,payload TEXT);
                CREATE TABLE refs(record_id TEXT,source_id TEXT,locator TEXT);
                CREATE TABLE sources(source_id TEXT,payload TEXT);
                CREATE TABLE explicit_links(source_id TEXT,lead_locator TEXT,result_locator TEXT);
                CREATE TABLE evidence(source_id TEXT,locator TEXT,parent_locator TEXT,kind TEXT,stream TEXT,line_no INTEGER,payload TEXT);
                INSERT INTO sources VALUES('source-a','{"path":"fixture.db"}');
                INSERT INTO explicit_links VALUES('source-a','lead:1','result:1');
            """)
            records = {}
            for key, raw in versions.items():
                record = dict(raw_fields=raw,canonical_name=raw['store_name'],canonical_city='Omak',
                              canonical_state='WA',record_kind='leads',flags=[])
                records[key] = (0,record)
                db.execute('INSERT INTO records VALUES(?,?)',(key,json.dumps(record)))
            db.executemany("INSERT INTO refs VALUES(?,'source-a',?)",
                           ((HISTORICAL,'result:1'),(ORPHAN_VERSION,'lead:1')))
            index_archive(db,records,self.tasks.path,'fixture')

    def create(self, ids, key=None):
        return self.mail.create({'id':key or str(uuid4()),'merchants':ids},workspace=self.workspace,
                                validate=self.scheduler.prepare)

    def test_preview_diagnostics_reports_multiple_reasons_without_saving(self):
        with closing(self.mail.connect()) as db, db:
            db.execute("UPDATE leads SET unsubscribed_at='2026-12-04' WHERE id=21")
            before=db.execute('SELECT count(*) FROM leads').fetchone()[0]
        result=self.mail.create({'id':str(uuid4()),'merchants':[1,AMBIGUOUS],'template_version':999},
                                workspace=self.workspace,validate=self.scheduler.prepare,diagnose=True)
        issues=result['issues']
        self.assertTrue(any(issue['target']=='template' for issue in issues))
        self.assertTrue(any(issue['target']=='merchant' and issue['merchant']==1 for issue in issues))
        self.assertTrue(any(issue['target']=='merchant' and issue['merchant']==AMBIGUOUS for issue in issues))
        with closing(self.mail.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM dashboard_mail_preview').fetchone()[0],0)
            self.assertEqual(db.execute('SELECT count(*) FROM leads').fetchone()[0],before)

    @unittest.skipUnless(os.environ.get('ROKT_TEST_CHROME'), 'Set ROKT_TEST_CHROME to test the overview')
    def test_overview_reads_map_and_review_as_independent_progress(self):
        from playwright.sync_api import sync_playwright, expect

        root = self.tasks.path.parent.parent
        report = {'census': {'management_rows': 2}, 'updated_at': '2026-12-04T07:07:43+00:00',
                  'counts': {'find_website': {'complete': 1, 'queued': 1}}, 'results': {}}
        (root / 'merchant-pool-review-progress.json').write_text(json.dumps(report), encoding='utf-8')
        maps_runs = [
            {'id': 'map-one', 'city': 'Omak', 'state': 'WA', 'source': 'browser_maps', 'status': 'finished',
             'count': 7, 'batch': {'id': 'map-one', 'position': 1}},
            {'id': 'map-two', 'city': 'Sultan', 'state': 'WA', 'source': 'browser_maps', 'status': 'queued',
             'count': 0, 'batch': {'id': 'map-one', 'position': 2}},
        ]
        self.enterContext(patch.object(self.maps, 'snapshot', return_value={'runs': maps_runs}))
        self.enterContext(patch.object(self.maps, 'queue_head', return_value=maps_runs[1]))
        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1', 0), self.handler))
        Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ['ROKT_TEST_CHROME'])
            page = browser.new_page()
            for path in ('/', '/workspace'):
                with self.subTest(path=path):
                    page.goto(url + path)
                    page.locator('.nav[data-view="overview"]').click()
                    expect(page.locator('#mac-queue-status')).to_have_text('等待用户确认')
                    expect(page.locator('#overview-map-stage')).to_contain_text('下一座 Sultan')
                    expect(page.locator('#overview-map-counts')).to_contain_text('本批已保存商家记录7')
                    if page.locator('#overview-map-cities').get_attribute('open') is None:
                        page.locator('#overview-map-cities summary').click()
                    expect(page.locator('#overview-map-cities li')).to_have_text(
                        ['Omak · WA · 已完成', 'Sultan · WA · 排队中'])
                    expect(page.locator('#overview-review-status')).to_have_text('运行状态待核实')
                    counts = page.locator('#overview-review-counts')
                    expect(counts.get_by_text('核验发现公开邮箱')).to_be_visible()
                    expect(page.locator('#overview-review-label')).to_contain_text('50%')
                    expect(page.locator('#overview-total-records')).to_have_text('3')
                    expect(page.locator('#overview-review-bar')).to_have_attribute('value', '1')
                    response = page.request.get(url + '/api/contact-review-progress')
                    self.assertTrue(response.ok)
                    self.assertEqual(response.json()['progress']['remaining'], 1)
                    page.reload()
                    page.locator('.nav[data-view="overview"]').click()
                    expect(page.locator('#overview-map-cities li').first).to_be_visible()
                    expect(page.locator('details').filter(has=page.get_by_text('高级记录',exact=True))).not_to_have_attribute('open','')
                    self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            browser.close()

    @unittest.skipUnless(os.environ.get('ROKT_TEST_CHROME'), 'Set ROKT_TEST_CHROME to test plan guidance')
    def test_schedule_lists_independent_failures_and_preserves_inputs(self):
        from playwright.sync_api import sync_playwright, expect

        key=self.create([1])['id']
        with closing(self.mail.connect()) as db, db:
            entries=json.loads(db.execute('SELECT entries FROM dashboard_mail_preview WHERE id=?',(key,)).fetchone()[0])
            entries[0]['html']='<p>REPLACE_WITH_VERIFIED_COMPANY_MAILING_ADDRESS</p>'
            db.execute('UPDATE dashboard_mail_preview SET entries=? WHERE id=?',(json.dumps(entries),key))
            db.execute("UPDATE leads SET unsubscribed_at='2026-12-04' WHERE id=21")
        self.scheduler.control(True)
        server=self.enterContext(ThreadingHTTPServer(('127.0.0.1',0),self.handler))
        Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        base=f'http://127.0.0.1:{server.server_port}'
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(executable_path=os.environ['ROKT_TEST_CHROME'])
            page=browser.new_page(viewport={'width':1280,'height':850})
            page.goto(base+'/#plans')
            page.get_by_text('草稿',exact=True).click()
            page.locator('.plan-groups').get_by_role('button',name='查看详情',exact=True).click()
            mode=page.get_by_label('发送方式')
            mode.select_option('later')
            local=page.get_by_label('我的地区时区')
            local.fill('wrong zone')
            page.get_by_role('button',name='核对整批发送').click()
            alert=page.get_by_role('alert').filter(has_text='目前还不能安排发送')
            if destination := os.environ.get('ROKT_ACCEPT_OUT'):
                page.screenshot(path=destination+'/mail-check-isolated.png',full_page=True)
            for message in ('发送日期和时间','公司实际邮寄地址','未达到正式发送资格','邮件发送已暂停',
                            '正式发送授权','请先发布正式模板'):
                expect(alert).to_contain_text(message)
            expect(local).to_be_focused()
            local.fill('Asia/Taipei')
            expect(alert).not_to_contain_text('有效的地区时区')
            alert.get_by_role('button',name='去发布模板').click()
            expect(page.locator('#view-templates')).to_be_visible()
            page.get_by_role('button',name='返回原邮件计划').click()
            expect(mode).to_have_value('later')
            expect(local).to_have_value('Asia/Taipei')
            expect(page.get_by_role('button',name='确认整批发送')).to_have_count(0)
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            browser.close()
        with closing(self.mail.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM dashboard_mail_dispatch').fetchone()[0],0)

    @unittest.skipUnless(os.environ.get('ROKT_TEST_CHROME'), 'Set ROKT_TEST_CHROME to test template deletion')
    def test_delete_template_from_dashboard_keeps_saved_plan(self):
        from playwright.sync_api import sync_playwright, expect

        for revision, subject in enumerate(('Published subject', 'Historical subject')):
            templates.save(self.mail.store, {'revision':revision,'subject':subject,
                                             'html':'<p>Original HTML</p>','text':'Original text'})
        templates.publish(self.mail.store, {'version':1,'expected':None})
        plan = self.mail.create({'id':str(uuid4()),'merchants':[1],'template_version':2})
        original = self.mail.plans()
        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1',0),self.handler))
        Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ['ROKT_TEST_CHROME'])
            page = browser.new_page(viewport={'width':1440,'height':1000})
            page.on('dialog',lambda dialog: dialog.accept())
            page.goto(url+'/')
            page.locator('.nav[data-view="templates"]').click()
            versions = page.locator('#template-versions')
            expect(versions).to_have_value('2')
            page.get_by_text('历史版本与内部检查',exact=True).click()
            delete = page.get_by_role('button',name='删除所选历史版本')
            delete.click()
            expect(page.locator('#template-message')).to_contain_text('已保存计划 1 份')
            name=page.get_by_label('模板名称')
            name.fill('通用零售商｜TikTok 热销背书')
            page.get_by_role('button',name='重命名').click()
            expect(page.locator('#template-message')).to_contain_text('已重命名')
            name.fill('独立副本')
            page.get_by_role('button',name='复制所选版本').click()
            expect(page.locator('#template-subject')).to_have_value('Historical subject')
            expect(versions.locator('option').first).to_contain_text('第 1 版')
            page.get_by_role('button',name='归档模板').click()
            expect(page.locator('#template-publication')).to_have_text('此模板已归档')
            page.goto(url+'/workspace')
            page.locator('.nav[data-view="templates"]').click()
            expect(page.locator('#template-publication')).to_have_text('此模板已归档')
            page.get_by_role('button',name='恢复模板').click()
            expect(page.locator('#template-message')).to_contain_text('已恢复')
            page.get_by_text('历史版本与内部检查',exact=True).click()
            delete.click()
            expect(versions.locator('option').first).to_have_text('暂无保存版本')
            name.fill('全新模板')
            page.get_by_role('button',name='新建独立模板').click()
            expect(page.locator('#template-message')).to_contain_text('已新建')
            expect(page.locator('#template-subject')).to_have_value('')
            page.locator('#template-catalog').select_option(templates.TEMPLATE_ID)
            expect(name).to_have_value('通用零售商｜TikTok 热销背书')
            if destination:=os.environ.get('ROKT_ACCEPT_OUT'):
                page.screenshot(path=destination+'/template-manager-isolated.png',full_page=True)
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            browser.close()
        self.assertEqual(self.mail.plans(), original)
        self.assertEqual(self.mail.create({'id':plan['id'],'merchants':[1],'template_version':2}),plan)
        with closing(self.mail.connect()) as db:
            with self.assertRaises(templates.VersionConflict):
                templates.delete_version(self.mail.store, {'version':1,'confirmed':True},db)
            with self.assertRaises(templates.VersionConflict):
                templates.delete_version(self.mail.store, {'version':2,'confirmed':True},db)

    @unittest.skipUnless(os.environ.get('ROKT_TEST_CHROME'), 'Set ROKT_TEST_CHROME to test history navigation')
    def test_archive_panels_and_city_navigation_use_saved_sources(self):
        from playwright.sync_api import sync_playwright, expect
        orphan='observation:'+'5'*64
        with closing(sqlite3.connect(self.workspace.archive)) as db, db:
            db.execute("INSERT INTO records VALUES(?,?)",(orphan,json.dumps({
                'raw_fields':{'name':'Missing Location Shop','city':None,'state':'WA'}})))
            db.execute("INSERT INTO sources VALUES('batch',?)",
                       (json.dumps({'path':r'D:\archive\p16_batch30.json'}),))
            db.executemany("INSERT INTO refs VALUES(?,'batch',?)",((HISTORICAL,'row:1'),(HISTORICAL,'row:2')))
        server=self.enterContext(ThreadingHTTPServer(('127.0.0.1',0),self.handler))
        Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        url=f'http://127.0.0.1:{server.server_port}'
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(executable_path=os.environ['ROKT_TEST_CHROME'])
            page=browser.new_page()
            page.goto(url+'/')
            page.locator('.nav[data-view="history"]').click()
            expect(page.locator('#legacy-batch-file option')).to_have_count(1)
            page.get_by_role('button',name='读取快照',exact=True).click()
            expect(page.locator('#legacy-batch-note')).to_contain_text('筛选结果 1 条')
            expect(page.locator('#legacy-batch-records')).to_contain_text('Forest Quill Books')
            page.get_by_role('button',name='读取原始资料',exact=True).click()
            expect(page.locator('#unassigned-note')).to_contain_text('1 条历史资料版本的城市归属待核对')
            page.get_by_role('button',name='查看来源资料',exact=False).click()
            expect(page.locator('#unassigned-records')).to_contain_text('Missing Location Shop')
            page.route('**/api/retained-cities', lambda route: route.fulfill(json={
                'source_available': True,
                'items': [{'city_id': index, 'city': 'Omak', 'state': 'WA',
                           'name_status': 'recorded', 'count': 1, 'source_count': 0}
                          for index in range(1, 41)],
            }))
            page.locator('.nav[data-view="local-retained"]').click()
            page.get_by_role('button',name='查看资料',exact=True).first.click()
            retained_title = page.locator('#local-retained-title')
            expect(retained_title).to_contain_text('Omak, WA')
            expect(retained_title).to_be_focused()
            expect(retained_title).to_be_in_viewport()
            page.get_by_role('button',name='按州和城市查历史档案',exact=True).click()
            expect(page.locator('#city-list-title')).to_contain_text('WA')
            page.locator('#city-name-filter').fill('Omak')
            page.get_by_role('button',name='历史商家资料',exact=False).click()
            expect(page.locator('#historical-city-content')).to_contain_text('Forest Quill Books')
            page.locator('#historical-city-content article').filter(has_text='Forest Quill Books').first.get_by_role(
                'button',name='打开商家管理详情').click()
            expect(page.locator('#wb-editor')).to_be_visible()
            browser.close()

    def test_mixed_plan_reuses_links_and_keeps_versions_and_send_gate(self):
        self.assertEqual({row['id'] for row in self.workspace.list([],[])['rows']},{1,HISTORICAL,AMBIGUOUS})
        self.assertEqual(len(self.workspace.history_detail(HISTORICAL)['history']),3)
        self.assertEqual(self.workspace.history_detail(VERSION)['id'],HISTORICAL)
        self.assertTrue(self.workspace.history_detail(AMBIGUOUS)['identity_issue'])
        with self.assertRaisesRegex(ValueError,'商家身份关联已更新'):
            self.create([VERSION])
        plan = self.create([1,HISTORICAL])
        self.assertEqual(self.create([1,HISTORICAL],plan['id']),plan)
        again = self.create([HISTORICAL])
        self.assertNotEqual(again,plan)
        self.assertEqual([r['to'] for r in self.mail.plans()[-1]['entries']],[CURRENT_EMAIL,HISTORICAL_EMAIL])
        req = dict(id=plan['id'],mode='now',revision=0,local_zone='Asia/Taipei')
        review = self.scheduler.review(req)
        self.assertTrue(review['gate'])
        with self.assertRaises(ValueError):
            self.scheduler.confirm(req,review['approval'])
        with closing(self.mail.connect()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM dashboard_merchant_lead_links').fetchone()[0],1)
            self.assertEqual(tuple(db.execute('SELECT auto_sendable,manual_sendable FROM leads WHERE email=?',
                                             (HISTORICAL_EMAIL,)).fetchone()),(0,0))
            self.assertEqual(db.execute('SELECT count(*) FROM dashboard_mail_dispatch').fetchone()[0],0)
        with closing(self.mail.connect()) as db, db:
            db.execute("INSERT INTO suppression_list(email,reason) VALUES(?,'unsubscribed')",(HISTORICAL_EMAIL,))
        with self.assertRaises(ValueError):
            self.create([HISTORICAL])

    def test_saved_website_can_reverify_archived_contact_without_new_discovery(self):
        with closing(self.workspace._archive(write=True)) as archive, archive:
            for row in archive.execute('SELECT record_id,payload FROM records').fetchall():
                record = json.loads(row['payload'])
                record['raw_fields']['email_verified_on_official_site'] = 0
                archive.execute('UPDATE records SET payload=? WHERE record_id=?',(json.dumps(record),row['record_id']))
        with self.assertRaisesRegex(ValueError,'完整证据'):
            self.create([HISTORICAL])
        job = self.enrichment.submit([HISTORICAL])
        website = self.raw['official_website']
        with patch.object(self.enrichment,'_observe',return_value={'hinted':True,'pages':[
                {'url':website,'text':self.raw['evidence_snippet']}]}) as observe:
            self.enrichment.run_pending(job_id=job)
        self.assertEqual(observe.call_args.args[1],[website])
        self.assertEqual(observe.call_args.args[0]['id'],HISTORICAL)
        self.assertEqual(self.enrichment.snapshot(job)['items'][0]['state'],'complete')
        self.mail.create({'id':str(uuid4()),'merchants':[HISTORICAL]},workspace=self.workspace,
                         enrichment={item['merchant_id']:item for item in self.enrichment.snapshot(job)['items']},
                         validate=self.scheduler.prepare)

    def test_reverified_legacy_maps_card_uses_category_between_rating_and_street(self):
        with closing(self.workspace._archive(write=True)) as archive, archive:
            for row in archive.execute('SELECT record_id,payload FROM records').fetchall():
                record = json.loads(row['payload'])
                raw = record['raw_fields']
                raw.update(store_type='store',email_verified_on_official_site=0)
                if row['record_id'] == HISTORICAL:
                    raw.update(provider='browser_maps',source_url='https://www.google.com/maps/place/Forest+Quill+Books',
                               primary_type='Forest Quill Books Forest Quill Books 4.5(11) Used book store 51 Main St Closed')
                archive.execute('UPDATE records SET payload=? WHERE record_id=?',(json.dumps(record),row['record_id']))
        with self.assertRaisesRegex(ValueError,'完整证据'):
            self.create([HISTORICAL])
        job = self.enrichment.submit([HISTORICAL])
        with patch.object(self.enrichment,'_observe',return_value={'hinted':True,'pages':[
                {'url':self.raw['official_website'],'text':self.raw['evidence_snippet']}]}):
            self.enrichment.run_pending(job_id=job)
        with closing(self.mail.connect()) as db:
            self.assertEqual(self.scheduler._verified_candidate(db,HISTORICAL,HISTORICAL_EMAIL)['store_type'],'bookstore')
            db.execute("INSERT INTO suppression_list(email,reason) VALUES(?,'unsubscribed')",(HISTORICAL_EMAIL,))
            with self.assertRaises(ValueError):
                self.scheduler._customer(db,HISTORICAL,HISTORICAL_EMAIL,'test',link=True)

    @unittest.skipUnless(os.environ.get('ROKT_TEST_CHROME'), 'Set ROKT_TEST_CHROME to test the two browser entrances')
    def test_same_merchant_list_plan_and_refresh_in_both_entrances(self):
        from playwright.sync_api import sync_playwright, expect
        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1',0),self.handler))
        worker = Thread(target=server.serve_forever,daemon=True)
        worker.start()
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.environ['ROKT_TEST_CHROME'])
            page = browser.new_page()
            for path in ('/','/workbench'):
                with self.subTest(path=path):
                    page.goto(url+path+'?view=merchants#merchants')
                    prefix = '#wb-' if path=='/' else '#'
                    def control(name):
                        return page.locator(prefix+name)
                    expect(control('total-merchants')).to_have_text('3')
                    control('filter-merchants').fill('Quill')
                    control('contact-filter').select_option('email')
                    page.get_by_role('checkbox',name='选择 Harbor Quill Books').check()
                    page.get_by_role('checkbox',name='选择 Forest Quill Books').check()
                    expect(page.get_by_role('checkbox',name='选择 Unknown Quill Books')).to_be_disabled()
                    control('preview-selected').click()
                    with page.expect_response(lambda r:r.url.endswith('/api/mail-plans') and r.request.method=='POST') as response:
                        control('build-plan').click()
                    receipt = response.value.json()
                    self.assertTrue(response.value.ok,receipt)
                    expect(control('mail-preview')).to_contain_text(HISTORICAL_EMAIL)
                    expect(control('mail-preview')).to_contain_text(CURRENT_EMAIL)
                    page.reload()
                    if path=='/':
                        page.get_by_role('button', name='客户开发').click()
                    else:
                        page.locator('button[data-view="plans"]').click()
                    page.locator('.plan-groups').get_by_text('草稿',exact=True).click()
                    page.locator(f'[data-plan-id="{receipt["id"]}"]').get_by_role('button',name='查看详情').click()
                    expect(control('mail-preview')).to_contain_text(HISTORICAL_EMAIL)
                    expect(control('mail-preview')).to_contain_text(CURRENT_EMAIL)
                    queue = page.request.get(url+'/api/queue').json()
                    self.assertTrue(queue['maps_queue_paused'])
                    self.assertIsNone(queue['maps_queue_head'])
            browser.close()

    @unittest.skipUnless(os.environ.get('ROKT_TEST_CHROME'), 'Set ROKT_TEST_CHROME to test the two browser entrances')
    def test_outreach_preview_confirm_and_refresh_in_both_entrances(self):
        from playwright.sync_api import sync_playwright, expect
        from inventory_source.mail_account import PROFILE
        self.enterContext(patch('preview.template_qa.settings_from',return_value={**PROFILE,
            'BD_SMTP_PASS':'fixture','BD_TEST_MODE':'false'}))
        self.scheduler.control(False)
        with closing(self.mail.connect()) as db, db:
            db.execute("UPDATE system_config SET value='false' WHERE key='standing_authorization'")
            db.execute("UPDATE lead_discovery_results SET primary_type='Book store' WHERE id=1")
        templates.manage(self.mail.store,{'action':'types','template_id':templates.TEMPLATE_ID,'types':['book']})
        templates.save(self.mail.store,{'revision':0,'html':'<p>Fixture</p>','text':'Fixture','subject':'Fixture'})
        templates.publish(self.mail.store,{'version':1,'expected':None})
        templates.save_mailing_address(self.mail.store,{'address':'','confirmed':True})
        server = self.enterContext(ThreadingHTTPServer(('127.0.0.1',0),self.handler))
        Thread(target=server.serve_forever,daemon=True).start()
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'
        start = date.today()+timedelta(days=7)
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(executable_path=os.environ['ROKT_TEST_CHROME'])
            page=browser.new_page()
            page.goto(url+'/?view=merchants#merchants')
            page.get_by_text('跨页快速选择',exact=True).click()
            page.get_by_role('button',name='选前 N 家').click()
            expect(page.get_by_text('快照内符合资格 2 家。',exact=False)).to_be_visible()
            expect(page.get_by_role('checkbox',name='选择 Harbor Quill Books')).to_be_checked()
            expect(page.get_by_role('checkbox',name='选择 Forest Quill Books')).to_be_checked()
            page.goto(url+'/?view=plans#plans')
            page.get_by_label('开始日期').fill(start.isoformat())
            with page.expect_response(lambda r:r.url.endswith('/api/mail-outreach') and r.request.method=='POST') as response:
                page.get_by_role('button',name='预览并确认安排',exact=True).click()
            review=response.value.json()
            self.assertTrue(response.value.ok,review)
            self.assertEqual({entry['to'] for entry in review['entries']},{HISTORICAL_EMAIL,CURRENT_EMAIL},review)
            panel=page.locator('.outreach-activities')
            panel.get_by_text('查看 2 个实际收件人').click()
            expect(panel.get_by_text(HISTORICAL_EMAIL,exact=False)).to_be_visible()
            expect(panel.get_by_text(CURRENT_EMAIL,exact=False)).to_be_visible()
            expect(panel.get_by_role('heading',name='发送计划预览 · 2 封')).to_be_visible()
            expect(panel.get_by_text('暂时无法确认发送安排',exact=False)).to_be_visible()
            expect(panel.get_by_role('button',name='确认安排',exact=True)).to_be_disabled()
            panel.get_by_role('button',name='设置公司邮寄地址').click()
            field=page.get_by_label('公司真实邮寄地址',exact=True)
            expect(field).to_be_visible()
            expect(page.locator('#mailing-address-status')).to_have_text('待配置')
            field.fill('42 Fixture Road\nTaipei, Taiwan')
            page.locator('#mailing-address-confirmed').check()
            page.get_by_role('button',name='保存公司邮寄地址').click()
            expect(page.locator('#mailing-address-status')).to_have_text('已配置')
            page.reload()
            expect(page.locator('#mailing-address-status')).to_have_text('已配置')
            expect(field).to_have_value('42 Fixture Road\nTaipei, Taiwan')
            page.get_by_role('button',name='返回原邮件计划').click()
            with closing(self.mail.connect()) as db, db:
                self.assertEqual(db.execute('SELECT count(*) FROM dashboard_mail_dispatch').fetchone()[0],0)
                db.execute("INSERT OR REPLACE INTO system_config(key,value) VALUES ('standing_authorization','true')")
            expect(page.get_by_label('开始日期')).to_have_value(start.isoformat())
            page.get_by_role('button',name='预览并确认安排',exact=True).click()
            expect(panel.get_by_role('button',name='确认安排',exact=True)).to_be_enabled()
            with page.expect_response(lambda r:r.url.endswith('/api/mail-outreach') and r.request.method=='POST') as response:
                page.get_by_role('button',name='确认安排',exact=True).click()
            receipt=response.value.json()
            self.assertTrue(response.value.ok,receipt)
            self.assertEqual(receipt['scheduled'],2,receipt)
            for path in ('/','/workbench'):
                page.goto(url+path+'?view=plans#plans')
                page.reload()
                page.locator('.plan-groups .outreach-item').get_by_text('查看详情',exact=True).click()
                expect(page.get_by_text('通过资格 2 家 · 已安排 2 封',exact=False)).to_be_visible()
                queue=page.request.get(url+'/api/queue').json()
                self.assertTrue(queue['maps_queue_paused'])
                self.assertIsNone(queue['maps_queue_head'])
            browser.close()

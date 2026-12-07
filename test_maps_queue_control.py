"""Isolated queue-control checks; no collector or network is started."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
import json
import threading
import urllib.error
import urllib.request
import http.cookiejar
from http.server import ThreadingHTTPServer
from uuid import uuid4

from maps_workflow import MapsWorkflow, FINISH_REASON


class QueueControlTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='rokt-queue-control-')
        self.flow = MapsWorkflow.__new__(MapsWorkflow)
        self.flow.path = Path(self.tmp.name) / 'test.sqlite3'
        self.flow.pause_file = Path(self.tmp.name) / 'paused'
        self.flow.active_request_id = None
        with closing(self.flow._db()) as db, db:
            db.executescript('''
                CREATE TABLE retail_city_queue(id INTEGER PRIMARY KEY, city TEXT);
                CREATE TABLE dashboard_map_tasks(id TEXT, city_id INTEGER, status TEXT, finished_at TEXT, phase TEXT);
                CREATE TABLE job_runs(run_id TEXT, stage TEXT, status TEXT, finished_at TEXT, stop_reason TEXT, error TEXT);
                CREATE TABLE dashboard_map_events(id INTEGER PRIMARY KEY,run_id TEXT,event_json TEXT,created_at TEXT);
                INSERT INTO retail_city_queue VALUES(1, 'First'),(2, 'Second');
                INSERT INTO dashboard_map_tasks VALUES('a',1,'failed',NULL,'maps_search'),('b',2,'queued',NULL,'queued');
            ''')

    def tearDown(self):
        self.tmp.cleanup()

    def test_failed_or_incomplete_head_cannot_be_skipped(self):
        self.flow.pause_queue()
        self.assertEqual(self.flow.queue_head()['city'], 'First')
        with self.assertRaisesRegex(ValueError, 'First'):
            self.flow.resume_queue()
        self.assertTrue(self.flow.pause_file.exists())
        with closing(self.flow._db()) as db, db:
            db.execute("UPDATE dashboard_map_tasks SET status='finished', finished_at='time' WHERE id='a'")
        with self.assertRaises(ValueError):
            self.flow.resume_queue()  # task label alone is not a completion receipt
        self.assertTrue(self.flow.pause_file.exists())

    def test_receipted_head_allows_one_queued_city(self):
        self.flow.pause_queue()
        with closing(self.flow._db()) as db, db:
            db.execute("UPDATE dashboard_map_tasks SET status='finished', finished_at='time' WHERE id='a'")
            db.execute("INSERT INTO job_runs VALUES('a','inventory_maps','stopped','time',?,'')", (FINISH_REASON,))
        self.assertEqual(self.flow.queue_head()['city'], 'Second')
        self.flow.resume_queue()
        self.assertFalse(self.flow.pause_file.exists())
        self.flow.pause_queue()
        self.assertTrue(self.flow.pause_file.exists())


class QueueControlApiTests(unittest.TestCase):
    def test_stopped_verification_keeps_partial_results_and_waits_for_resume(self):
        from inventory_tasks import InventoryTasks, places
        from merchant_enrichment import MerchantEnrichment
        from test_maps_workflow import map_merchant

        root=Path(self.enterContext(tempfile.TemporaryDirectory()))
        tasks=InventoryTasks(root/'inventory')
        maps=MapsWorkflow(tasks,MerchantEnrichment(tasks.path,root/'evidence.sqlite3'))
        cities=[p['id'] for name in ('Quincy','Sequim') for p in places.load() if p['name']==name and p['state']=='WA']
        key=str(uuid4())
        maps.submit_batch(key,cities)
        maps.pause_queue()
        merchant=map_merchant(key='partial-result',city='Quincy')
        merchant['raw_payload']['detail_status']='parse_incomplete'
        query={'query_family':'toy store','query':'toy store Quincy WA','snapshot_id':'snapshot',
               'status':'access_blocked','terminal_evidence':'unconfirmed','results_count':1}
        capture={'status':'access_blocked','requested_families':['toy store','book store','gift shop'],
                 'queries':[query],'results':[merchant],'query_runs':[{**query,'results':[merchant],
                  'raw_observations':[{'detail_navigation':{'http_status':429},
                                       'detail_error':'VERIFICATION_REQUIRED'}]}]}
        with closing(maps._db()) as db, db:
            db.execute("UPDATE dashboard_map_tasks SET status='failed',phase='saving_results',collector_json=? WHERE id=?",
                       (json.dumps(capture),key))
            db.execute("""INSERT INTO job_runs(run_id,stage,business_date,status,process_id,dry_run,finished_at,error)
                          VALUES(?,'inventory_maps','2026-12-04','failed',1,0,'time','VERIFICATION_REQUIRED')""",(key,))
            task=db.execute("""SELECT t.*,q.city,q.state FROM dashboard_map_tasks t JOIN retail_city_queue q
                               ON q.id=t.city_id WHERE t.id=?""",(key,)).fetchone()
            maps._save_results(db,task,capture)
        self.assertFalse(maps.run_receipts(key)['partial_skip']['allowed'])
        maps._progress(key,{**query,'phase':'maps_query_started'})
        maps._progress(key,{**query,'phase':'maps_query_finished'})
        proof=maps.run_receipts(key)['partial_skip']
        self.assertTrue(proof['allowed'],proof)
        self.assertEqual(proof['saved_count'],1)
        self.assertEqual([x['category'] for x in proof['gaps']],['toy store','book store','gift shop'])
        maps.active_request_id=key
        with self.assertRaises(ValueError):
            maps.skip_saved_conflict(key)
        maps.active_request_id=None
        maps.skip_saved_conflict(key)
        receipt=maps.run_receipts(key)
        self.assertEqual(receipt['status'],'skipped')
        self.assertEqual(receipt['saved_count'],1)
        self.assertEqual(receipt['receipts'][0]['status'],'failed')
        self.assertEqual(receipt['partial_skip_receipt']['http_status'],429)
        self.assertEqual(maps.queue_head()['city'],'Sequim')
        self.assertTrue(maps.pause_file.exists())
        self.assertFalse(maps.process_one())

    def test_http_pause_and_resume_respect_failed_head(self):
        from inventory_tasks import InventoryTasks, places, bd_db
        from merchant_enrichment import MerchantEnrichment
        from development.local_dashboard_v3_candidate.server import Dashboard
        from preview import preview_handler, offline
        old_path=bd_db.DB_PATH
        with tempfile.TemporaryDirectory(prefix='rokt-queue-api-') as folder:
            root=Path(folder)
            tasks=InventoryTasks(root/'inventory')
            enrichment=MerchantEnrichment(tasks.path,root/'evidence.sqlite3')
            maps=MapsWorkflow(tasks,enrichment)
            cities=[next(p for p in places.load() if p['name']==name and p['state']=='WA') for name in ('Bellevue','Redmond','Olympia','Tacoma')]
            run_id=str(uuid4())
            maps.submit_batch(run_id,[p['id'] for p in cities[:3]])
            maps.submit_batch(str(uuid4()),[cities[3]['id']])
            dashboard=Dashboard(store=root/'dashboard',db=tasks.path,reader=offline)
            server=ThreadingHTTPServer(('127.0.0.1',0),preview_handler(dashboard,tasks,enrichment,maps))
            thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
            try:
                base='http://127.0.0.1:'+str(server.server_port)
                client=urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
                client.open(base+'/').read()
                csrf=json.load(client.open(base+'/api/session'))['csrf']
                initial=json.load(client.open(base+'/api/queue'))
                self.assertEqual(initial['maps_batch']['id'],run_id)
                self.assertEqual([city['city'] for city in initial['maps_batch']['cities']],
                                 ['Bellevue','Redmond','Olympia'])
                self.assertEqual(initial['maps_batch']['counts']['queued'],3)
                def post(action):
                    request=urllib.request.Request(base+'/api/maps-queue-control',
                        data=json.dumps({'action':action}).encode(),
                        headers={'Content-Type':'application/json','X-Dashboard-Token':csrf})
                    return json.load(client.open(request))
                self.assertTrue(post('pause')['maps_queue_paused'])
                self.assertFalse(post('resume')['maps_queue_paused'])
                post('pause')
                with closing(maps._db()) as db, db:
                    db.execute("UPDATE dashboard_map_tasks SET status='failed' WHERE id=?",(run_id,))
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    post('resume')
                self.assertEqual(caught.exception.code,400)
                self.assertTrue(maps.pause_file.exists())
                from test_maps_category_review import capture_for
                capture,_=capture_for('book store')
                with closing(maps._db()) as db, db:
                    db.execute("UPDATE dashboard_map_tasks SET status='queued',collector_json=? WHERE id=?",(json.dumps(capture),run_id))
                    db.execute("INSERT INTO job_runs(run_id,stage,business_date,status,process_id,dry_run,finished_at,error) VALUES(?,'inventory_maps','2026-01-01','failed',1,0,'time',?)",(run_id+':failed:test', '类别结果与已保存商家不一致'))
                    db.execute("INSERT INTO dashboard_map_events(run_id,event_json,created_at) VALUES(?,?,?)",(run_id,json.dumps({'phase':'maps_query_finished','query_family':'book store','snapshot_id':'snapshot'}),'time'))
                self.assertTrue(maps.pause_file.exists())
                self.assertEqual(maps.queue_head()['status'],'interrupted')
                queue=json.load(client.open(base+'/api/queue'))
                projected=next(run for run in queue['runs'] if run['id']==run_id)
                self.assertEqual(queue['maps_queue_head']['status'],projected['status'])
                self.assertEqual(projected['status'],'interrupted')
                self.assertEqual(queue['maps_batch']['counts']['blocked'],1)
                receipt=json.load(client.open(base+'/api/maps-run/'+run_id))
                self.assertEqual(receipt['saved_count'],0)
                self.assertEqual(receipt['recovery']['state'],'unavailable')
                for token,code in ((None,403),(csrf,400)):
                    headers={'Content-Type':'application/json'}
                    if token:headers['X-Dashboard-Token']=token
                    request=urllib.request.Request(base+'/api/maps-recover-saved',
                        data=json.dumps({'request_id':run_id}).encode(),headers=headers)
                    with self.assertRaises(urllib.error.HTTPError) as denied:
                        client.open(request)
                    self.assertEqual(denied.exception.code,code)
                with self.assertRaises(ValueError):maps.resume_queue()
                with self.assertRaises(ValueError):maps.retry(run_id)
                maps.pause_file.unlink()
                self.assertFalse(maps.process_one())
                maps.pause_queue()
                from test_maps_workflow import map_merchant
                one=map_merchant(key='source-one');two=map_merchant(key='source-two')
                normal=map_merchant(key='normal',name='Independent Toys',address='888 Main Street')
                # Even a shared place_id is not permission to merge two source IDs.
                one['place_id']=two['place_id']='shared-place-id'
                normal['place_id']=''
                with closing(maps._db()) as db, db:
                    task=db.execute('SELECT t.*,q.city,q.state FROM dashboard_map_tasks t JOIN retail_city_queue q ON q.id=t.city_id WHERE t.id=?',(run_id,)).fetchone()
                    eligible,_=maps._save_results(db,task,{'results':[one,two,normal]})
                    members=db.execute('SELECT validation_status FROM dashboard_map_members WHERE run_id=? ORDER BY merchant_id',(run_id,)).fetchall()
                    conflicts=db.execute('SELECT result_json FROM dashboard_map_conflicts WHERE run_id=?',(run_id,)).fetchall()
                    self.assertEqual(len(conflicts),1)
                    self.assertEqual(json.loads(conflicts[0]['result_json'])['provider_result_id'],'source-two')
                    self.assertEqual([m['validation_status'] for m in members].count('location_review'),1)
                    self.assertEqual(len(eligible),1)
                req=lambda:urllib.request.Request(base+'/api/maps-skip-conflict',data=json.dumps({'request_id':run_id}).encode(),headers={'Content-Type':'application/json','X-Dashboard-Token':csrf})
                maps.active_request_id=run_id
                with self.assertRaises(urllib.error.HTTPError):client.open(req())
                maps.active_request_id=None
                with self.assertRaises(urllib.error.HTTPError):client.open(req())
                self.assertEqual(maps.queue_head()['id'],run_id)
                self.assertTrue(maps.pause_file.exists())
                # Only the isolated fixture moves past the deliberately unknown head.
                with closing(maps._db()) as db, db:
                    db.execute("UPDATE dashboard_map_tasks SET status='skipped',phase='deferred_user_review' WHERE id=?",(run_id,))
                self.assertFalse(post('resume')['maps_queue_paused'])
                post('pause')
                self.assertTrue(maps.pause_file.exists())
                post('resume')
                from test_maps_workflow import source_capture
                for city in ('Redmond','Olympia'):
                    head=maps.queue_head()
                    self.assertEqual(head['city'],city)
                    if city=='Redmond':
                        capture=source_capture(city,results=[],terminal_evidence='no_results')
                        with closing(maps._db()) as db, db:
                            db.execute("UPDATE dashboard_map_tasks SET status='failed',phase='saving_results',collector_json=? WHERE id=?",(json.dumps(capture),head['id']))
                            db.execute("INSERT INTO job_runs(run_id,stage,business_date,status,process_id,dry_run,finished_at,error) VALUES(?,'inventory_maps','2026-01-01','failed',1,0,'time','fixture failure')",(head['id'],))
                        for run in capture['query_runs']:
                            run['browser_stopped']=True
                        with closing(maps._db()) as db, db:
                            db.execute("UPDATE dashboard_map_tasks SET collector_json=? WHERE id=?",(json.dumps(capture),head['id']))
                        for query in capture['queries']:
                            maps._progress(head['id'],{**query,'phase':'maps_query_started'})
                            maps._progress(head['id'],{**query,'phase':'maps_query_finished'})
                        post('pause')
                        request=urllib.request.Request(base+'/api/maps-skip-conflict',
                            data=json.dumps({'request_id':head['id']}).encode(),
                            headers={'Content-Type':'application/json','X-Dashboard-Token':csrf})
                        skipped=json.load(client.open(request))
                        self.assertEqual(skipped['receipt']['status'],'skipped')
                        self.assertEqual(skipped['receipt']['receipts'][0]['error'],'fixture failure')
                        self.assertEqual(skipped['maps_batch']['counts']['skipped'],2)
                        self.assertTrue(skipped['maps_queue_paused'])
                        post('resume')
                        continue
                    with closing(maps._db()) as db, db:
                        db.execute("UPDATE dashboard_map_tasks SET status='running',phase='contact_checks',contact_job='' WHERE id=?",(head['id'],))
                        db.execute("INSERT INTO job_runs(run_id,stage,business_date,status,process_id,dry_run) VALUES(?,'inventory_maps','2026-01-01','running',1,0)",(head['id'],))
                        task=db.execute('SELECT * FROM dashboard_map_tasks WHERE id=?',(head['id'],)).fetchone()
                    self.assertTrue(maps._check_contacts(task))
                    self.assertEqual(maps.pause_file.exists(),city=='Olympia')
                self.assertEqual(maps.queue_head()['city'],'Tacoma')
                self.assertFalse(maps.batch_marker.exists())
                # A broken category receipt must not prevent an independently
                # valid saved merchant from getting a contact lookup.
                def inconsistent_capture(city,state,**kwargs):
                    capture=source_capture(city)
                    capture["query_runs"].clear()
                    return capture
                maps.collector=inconsistent_capture
                post('resume')
                self.assertTrue(maps.process_one())
                tacoma=next(r for r in maps.snapshot()['runs'] if r['city']=='Tacoma')
                self.assertEqual(tacoma['status'],'failed')
                self.assertEqual(tacoma['stage_summary']['maps']['state'],'failed')
                self.assertEqual(tacoma['stage_summary']['contacts']['total'],1)
                self.assertEqual(tacoma['stage_summary']['contacts'].get('queued'),1)
            finally:
                server.shutdown();server.server_close();thread.join();tasks.stop.set()
                bd_db.DB_PATH=old_path


if __name__ == '__main__':
    unittest.main()

"""Maps workflow acceptance checks, using temporary databases and offline fixtures."""
from contextlib import closing
from pathlib import Path
from uuid import uuid4
import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from inventory_tasks import InventoryTasks, bd_db, places
from mail_preview import MailPreview
from merchant_enrichment import MerchantEnrichment
from discovery.normalizer import normalize_business_name, normalize_address, normalize_phone
from outreach_control import RETAIL_QUERY_FAMILIES


def map_merchant(city="Bellevue", *, key=None, name="Cedar Toys", address="123 Main Street"):
    key = key or "map-" + city.lower().replace(" ", "-") + "-1"
    return {
        "provider": "browser_maps", "provider_result_id": key, "place_id": key,
        "business_name": name, "formatted_address": address + ", " + city + ", WA",
        "city": city, "state": "WA", "country": "US", "phone": "4255550100",
        "website": "https://cedartoys.example/", "primary_type": "toy_store", "types": ["toy_store"],
        "source_url": "https://www.google.com/maps/place/" + key,
        "source_query": "toy store " + city + " WA", "raw_payload": {"fixture": key},
    }


def source_capture(city="Bellevue", *, results=None, status="ok", terminal_evidence="end_of_list", error=""):
    results = results if results is not None else [map_merchant(city)]
    queries = [{"query": family + " " + city + " WA", "query_family": family,
                "status": status if index == 0 else "ok", "error": error if index == 0 else "",
                "results_count": len(results) if index == 0 else 0,
                "stop_reason": ("max_results" if status == "partial" else terminal_evidence) if index == 0 else "no_results",
                "terminal_evidence": terminal_evidence if index == 0 else "no_results"}
               for index, family in enumerate(RETAIL_QUERY_FAMILIES)]
    runs=[]
    for index, query in enumerate(queries):
        found=results if index==0 else []
        query["snapshot_id"]="fixture-"+query["query_family"]
        runs.append({**query, "results": found, "navigation": {"http_status": 200},
                     "max_results": max(len(found),1), "list_candidates": len(found),
                     "raw_observations": [{"business_name": item["business_name"], "detail_status": "ok",
                                           "detail_navigation": {"http_status": 200}} for item in found]})
    return {
        "provider": "browser_maps", "city": city, "state": "WA",
        "query": "toy store " + city + " WA", "results": results, "queries": queries, "query_runs": runs,
        "status": status, "error": error, "terminal_evidence": terminal_evidence,
        "coverage": "limited_sample" if status == "partial" else "confirmed_query_results",
        "errors": [error] if error else [],
        "request_count": 1,
        "requested_families": list(RETAIL_QUERY_FAMILIES),
        "executed_family_count": len(queries),
    }


def contact_observation(subject, hints):
    return {"hinted": bool(hints), "pages": [{
        "url": "https://cedartoys.example/contact", "status": 200, "title": subject["business_name"],
        "text": subject["business_name"] + " " + subject["city"] + " 123 Main Street "
                + subject["phone"] + " Contact info@cedartoys.example",
    }]}


class MapsWorkflowAcceptance(unittest.TestCase):
    def test_single_detail_receipt_is_bounded_not_exhausted(self):
        from maps_workflow import MapsWorkflow
        capture=source_capture(status='partial')
        query=capture['queries'][0]
        query.update(terminal_evidence='single_place',stop_reason='single_place_coverage_unknown',results_count=1)
        capture['query_runs'][0]={**query,
            'status':'partial','error':'','terminal_evidence':'single_place','list_candidates':1,'navigation':{'http_status':200},
            'raw_observations':[{'business_name':'One','detail_status':'ok','detail_navigation':{'http_status':200}}],
            'results':[{'business_name':'One','provider_result_id':'one','source_url':'https://www.google.com/maps/place/one'}]}
        MapsWorkflow._validate_capture(capture)
        query['stop_reason']=capture['query_runs'][0]['stop_reason']='unconfirmed'  # earlier saved receipt
        MapsWorkflow._validate_capture(capture)
        capture['query_runs'][0]['raw_observations'][0]['detail_status']='network_error'
        with self.assertRaises(RuntimeError): MapsWorkflow._validate_capture(capture)

    def setUp(self):
        self.original_path = bd_db.DB_PATH
        self.folder = tempfile.TemporaryDirectory(prefix="rokt-map-workflow-test-")
        self.root = Path(self.folder.name)
        self.tasks = InventoryTasks(self.root / "inventory")
        self.contacts = MailPreview(self.tasks.path, store=self.root / "contacts")
        self.enrichment = MerchantEnrichment(self.tasks.path, self.root / "evidence.sqlite3")
        self.enrichment._observe = contact_observation
        self.cities = {p["name"]: p["id"] for p in places.load()
                       if p["state"] == "WA" and p["name"] in {"Bellevue", "Redmond"}}

    def tearDown(self):
        self.tasks.stop.set()
        bd_db.DB_PATH = self.original_path
        self.folder.cleanup()

    def database(self):
        db = sqlite3.connect(self.tasks.path)
        db.row_factory = sqlite3.Row
        return db

    def legacy_city(self):
        """Seed one fully closed license run; no worker or network is started."""
        run_id = str(uuid4())
        self.tasks.submit_batch(run_id, [self.cities["Bellevue"]])
        merchant = map_merchant()
        raw = '{"original_license_payload":"must stay byte-for-byte","number":1}'
        with closing(self.database()) as db, db:
            city_id = db.execute("SELECT city_id FROM preview_requests WHERE id=?", (run_id,)).fetchone()[0]
            db.execute("""UPDATE retail_city_queue SET status='search_matrix_exhausted',
                completed_at='2026-12-01T00:00:00Z',completion_reason='search_matrix_exhausted' WHERE id=?""", (city_id,))
            db.execute("""INSERT INTO job_runs(run_id,stage,business_date,status,started_at,finished_at,stop_reason)
                VALUES(?,'inventory','2026-12-01','stopped','2026-12-01T00:00:00Z','2026-12-01T00:00:01Z',
                'city_closed_waiting_for_user_selection')""", (run_id,))
            result_id = db.execute("""INSERT INTO lead_discovery_results(provider,provider_result_id,place_id,
                business_name,normalized_business_name,formatted_address,normalized_address,city,state,
                phone,normalized_phone,website,raw_payload_json,active_city_id,discovered_at,last_seen_at,validation_status)
                VALUES('seattle_active_licenses','license-1','seattle-license:license-1',?,?,?,?,?,?,?,?,'',?,?,
                '2026-12-01T00:00:00Z','2026-12-01T00:00:00Z','website_lookup_pending')""",
                (merchant["business_name"], normalize_business_name(merchant["business_name"]),
                 merchant["formatted_address"], normalize_address(merchant["formatted_address"]),
                 "Bellevue", "WA", merchant["phone"], normalize_phone(merchant["phone"]), raw, city_id)).lastrowid
            city_before = dict(db.execute("SELECT * FROM retail_city_queue WHERE id=?", (city_id,)).fetchone())
            receipt_before = dict(db.execute("SELECT * FROM job_runs WHERE run_id=?", (run_id,)).fetchone())
        return run_id, result_id, raw, city_before, receipt_before

    def workflow(self, collector):
        from maps_workflow import MapsWorkflow
        return MapsWorkflow(self.tasks, self.enrichment, collector=collector, max_results_per_query=5)

    def state(self, workflow, run_id):
        return next(row for row in workflow.snapshot(summary_only=True)["runs"] if row["id"] == run_id)

    def finish_contacts(self, workflow):
        self.enrichment.run_pending(limit=20)
        workflow.process_one()

    def test_reuses_merchant_without_changing_closed_license_run_or_send_eligibility(self):
        legacy_id, merchant_id, raw, city_before, receipt_before = self.legacy_city()
        workflow = self.workflow(lambda city, state, **kwargs: source_capture(city))
        run_id = str(uuid4())
        workflow.submit_batch(run_id, [self.cities["Bellevue"]])
        workflow.process_one()
        self.assertNotEqual(self.state(workflow, run_id)["status"], "finished")
        rows = workflow.merchants(run_id)
        self.assertEqual([row["id"] for row in rows], [merchant_id])
        with closing(self.database()) as db:
            stored = db.execute("SELECT provider,raw_payload_json FROM lead_discovery_results WHERE id=?", (merchant_id,)).fetchone()
            self.assertEqual(tuple(stored), ("seattle_active_licenses", raw))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM dashboard_map_members WHERE run_id=?", (run_id,)).fetchone()[0], 1)
        self.finish_contacts(workflow)
        self.assertEqual(self.state(workflow, run_id)["status"], "finished")
        with closing(self.database()) as db:
            self.assertEqual(dict(db.execute("SELECT * FROM retail_city_queue WHERE id=?", (city_before["id"],)).fetchone()), city_before)
            self.assertEqual(dict(db.execute("SELECT * FROM job_runs WHERE run_id=?", (legacy_id,)).fetchone()), receipt_before)
            receipt = db.execute("SELECT stage,status,stop_reason FROM job_runs WHERE run_id=?", (run_id,)).fetchone()
            self.assertEqual(tuple(receipt), ("inventory_maps", "stopped", "map_round_saved_contacts_checked"))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM leads").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM final_send_plan").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT raw_payload_json FROM lead_discovery_results WHERE id=?", (merchant_id,)).fetchone()[0], raw)
        evidence = self.enrichment.snapshot()["items"]
        self.assertEqual(evidence[0]["state"], "complete")
        self.assertTrue(evidence[0]["result"]["email"])

    def test_next_city_waits_for_persisted_contact_results(self):
        calls = []
        def collect(city, state, **kwargs):
            if city == "Redmond":
                self.assertEqual(self.enrichment.snapshot()["counts"].get("complete"), 1)
                with closing(self.database()) as db:
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM dashboard_map_tasks WHERE status='finished'").fetchone()[0], 1)
            calls.append(city)
            return source_capture(city)
        workflow = self.workflow(collect)
        first = str(uuid4())
        workflow.submit_batch(first, [self.cities["Bellevue"], self.cities["Redmond"]])
        workflow.process_one()
        workflow.process_one()
        self.assertEqual(calls, ["Bellevue"])
        self.assertEqual(self.enrichment.snapshot()["counts"].get("queued"), 1)
        self.enrichment.run_pending(limit=20)
        for _ in range(3):
            workflow.process_one()
            if len(calls) == 2:
                break
        self.assertEqual(calls, ["Bellevue", "Redmond"])
        self.finish_contacts(workflow)
        self.assertTrue(all(row["status"] == "finished" for row in workflow.snapshot(True)["runs"]))
        with closing(self.database()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM lead_discovery_results").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM leads").fetchone()[0], 0)

    def test_fully_reconciled_failure_is_set_aside_and_batch_advances(self):
        calls=[]
        def collect(city,state,*,run_id,observe):
            calls.append(city)
            capture=source_capture(city,results=[],terminal_evidence='no_results')
            for query, run in zip(capture['queries'],capture['query_runs']):
                run['browser_stopped']=True
                observe({**query,'phase':'maps_query_started'})
                observe({**query,'phase':'maps_query_finished'})
            return capture
        workflow=self.workflow(collect)
        run_id=str(uuid4())
        workflow.submit_batch(run_id,[self.cities['Bellevue'],self.cities['Redmond']],safe_skip=True)
        with patch.object(workflow,'_check_contacts',side_effect=RuntimeError('isolated finalizer failure')):
            self.assertTrue(workflow.process_one())
        row=self.state(workflow,run_id)
        self.assertEqual(row['status'],'skipped')
        self.assertIn('已跳过',{item['kind'] for item in row['anomalies']})
        self.assertFalse(workflow.pause_file.exists())
        self.assertTrue(workflow.process_one())
        self.assertEqual(calls,['Bellevue','Redmond'])
        self.assertTrue(workflow.pause_file.exists())

    def interrupted_detail(self, city, observe, *, stopped=True, limited=False):
        merchant=map_merchant(city)
        merchant['raw_payload']['detail_status']='access_blocked' if limited else 'network_error'
        capture=source_capture(city,results=[merchant],
                               status='access_blocked' if limited else 'network_error',
                               terminal_evidence='unconfirmed',error='fixture detail interrupted')
        capture['queries']=capture['queries'][:1]
        capture['query_runs']=capture['query_runs'][:1]
        capture['requested_families']=['toy store','book store','gift shop']
        capture['executed_family_count']=1
        query=capture['queries'][0]
        run=capture['query_runs'][0]
        run['browser_stopped']=stopped
        run['raw_observations']=[{'business_name':merchant['business_name'],
                                  'detail_status':merchant['raw_payload']['detail_status'],
                                  'detail_navigation':{'http_status':429} if limited else {}}]
        observe({**query,'phase':'maps_query_started'})
        observe({**query,'phase':'maps_query_finished'})
        return capture

    def test_safe_skip_preserves_unknown_category_and_only_claims_next_city(self):
        calls=[]
        def collect(city,state,*,run_id,observe):
            calls.append(city)
            if city=='Bellevue':
                return self.interrupted_detail(city,observe)
            return source_capture(city,results=[],terminal_evidence='no_results')
        workflow=self.workflow(collect)
        run_id=str(uuid4())
        workflow.submit_batch(run_id,[self.cities['Bellevue'],self.cities['Redmond']],safe_skip=True)
        self.assertTrue(workflow.process_one())
        detail=workflow.run_receipts(run_id)
        self.assertEqual(self.state(workflow,run_id)['status'],'skipped')
        self.assertEqual(detail['partial_skip_receipt']['saved_count'],1)
        self.assertEqual(len(detail['partial_skip_receipt']['gaps']),3)
        self.assertEqual(len(detail['partial_skip_receipt']['unfinished_merchants']),1)
        self.assertEqual([r['status'] for r in detail['receipts']],['failed'])
        self.assertEqual(workflow.queue_head()['city'],'Redmond')
        self.assertTrue(workflow.process_one())
        self.assertEqual(calls,['Bellevue','Redmond'])
        self.assertTrue(workflow.pause_file.exists())

    def test_manual_pause_survives_safe_skip_and_restart(self):
        calls=[]
        def collect(city,state,*,run_id,observe):
            calls.append(city)
            if city=='Bellevue':
                workflow.pause_queue()
                return self.interrupted_detail(city,observe)
            return source_capture(city,results=[],terminal_evidence='no_results')
        workflow=self.workflow(collect)
        run_id=str(uuid4())
        workflow.submit_batch(run_id,[self.cities['Bellevue'],self.cities['Redmond']],safe_skip=True)
        workflow.process_one()
        self.assertEqual(self.state(workflow,run_id)['status'],'failed')
        self.assertEqual(workflow.pause_reason(),'user')
        workflow.skip_saved_conflict(run_id)
        restarted=self.workflow(collect)
        self.assertEqual(restarted.pause_reason(),'user')
        self.assertFalse(restarted.process_one())
        restarted.resume_queue()
        self.assertTrue(restarted.process_one())
        self.assertEqual(calls,['Bellevue','Redmond'])

    def assert_opted_in_batch_stays_paused(self, *, stopped, limited, expected):
        calls=[]
        def collect(city,state,*,run_id,observe):
            calls.append(city)
            return self.interrupted_detail(city,observe,stopped=stopped,limited=limited)
        workflow=self.workflow(collect)
        run_id=str(uuid4())
        workflow.submit_batch(run_id,[self.cities['Bellevue'],self.cities['Redmond']],safe_skip=True)
        self.assertTrue(workflow.process_one())
        proof=workflow.run_receipts(run_id)['partial_skip']
        self.assertEqual(proof['kind'],expected)
        self.assertFalse(proof['allowed'])
        self.assertFalse(proof['auto_allowed'])
        self.assertEqual(workflow.pause_reason(),'failure')
        with self.assertRaises(ValueError):
            workflow.skip_saved_conflict(run_id)
        self.assertFalse(workflow.process_one())
        self.assertEqual(calls,['Bellevue'])

    def test_opted_in_batch_stays_paused_for_platform_limit(self):
        self.assert_opted_in_batch_stays_paused(stopped=True,limited=True,expected='platform_restriction')

    def test_opted_in_batch_stays_paused_when_request_exit_is_unknown(self):
        self.assert_opted_in_batch_stays_paused(stopped=False,limited=False,expected='network_error')

    def test_source_conflict_is_isolated_with_both_original_observations(self):
        def collect(city,state,*,run_id,observe):
            first=map_merchant(city,key='source-first')
            second=map_merchant(city,key='source-second')
            first['place_id']=second['place_id']='fixture-shared-id'
            first['raw_payload']['detail_status']='parse_incomplete'
            capture=source_capture(city,results=[first,second])
            for query,run in zip(capture['queries'],capture['query_runs']):
                run['browser_stopped']=True
                observe({**query,'phase':'maps_query_started'})
                observe({**query,'phase':'maps_query_finished'})
            return capture
        workflow=self.workflow(collect)
        run_id=str(uuid4())
        workflow.submit_batch(run_id,[self.cities['Bellevue'],self.cities['Redmond']],safe_skip=True)
        with patch.object(workflow,'_check_contacts',side_effect=RuntimeError('isolated conflict finalizer')):
            self.assertTrue(workflow.process_one())
        proof=workflow.run_receipts(run_id)['partial_skip_receipt']
        self.assertEqual(proof['kind'],'source_conflict')
        self.assertEqual(proof['source_conflicts'],1)
        self.assertEqual(proof['saved_count'],1)
        with closing(self.database()) as db:
            member=json.loads(db.execute('SELECT result_json FROM dashboard_map_members WHERE run_id=?',(run_id,)).fetchone()[0])
            conflict=json.loads(db.execute('SELECT result_json FROM dashboard_map_conflicts WHERE run_id=?',(run_id,)).fetchone()[0])
        self.assertEqual({member['provider_result_id'],conflict['provider_result_id']},{'source-first','source-second'})
        self.assertEqual(workflow.queue_head()['city'],'Redmond')

    def test_user_pause_survives_same_batch_completion(self):
        workflow=self.workflow(lambda city,state,**kw:source_capture(city))
        run_id=str(uuid4())
        workflow.submit_batch(run_id,[self.cities['Bellevue'],self.cities['Redmond']])
        workflow.process_one()
        workflow.pause_queue()
        before=workflow.pause_file.read_bytes()
        self.finish_contacts(workflow)
        self.assertEqual(self.state(workflow,run_id)['status'],'finished')
        self.assertEqual(workflow.pause_file.read_bytes(),before)
        self.assertFalse(workflow.process_one())
        workflow.resume_queue()
        workflow.process_one()
        self.assertTrue(any(row['city']=='Redmond' and row['status']=='running' for row in workflow.snapshot()['runs']))

    def test_restart_leaves_existing_batch_paused_and_keeps_legacy_user_pause(self):
        calls=[]
        collector=lambda city,state,**kw: calls.append(city) or source_capture(city)
        workflow=self.workflow(collector)
        run_id=str(uuid4())
        workflow.submit_batch(run_id,[self.cities['Bellevue'],self.cities['Redmond']])
        self.assertFalse(workflow.pause_file.exists())
        restarted=self.workflow(collector)
        self.assertTrue(restarted.pause_file.exists())
        self.assertFalse(restarted.process_one())
        restarted.pause_queue()
        marker=restarted.pause_file.read_bytes()
        restarted.batch_marker.write_text('old marker',encoding='utf8')
        restarted=self.workflow(collector)
        self.assertEqual(restarted.pause_file.read_bytes(),marker)
        self.assertFalse(restarted.batch_marker.exists())
        restarted.resume_queue()
        restarted.process_one()
        self.assertEqual(calls,['Bellevue'])

    def test_contact_creation_intent_is_durable_before_submit_and_can_be_reused(self):
        from uuid import UUID, uuid5
        def collector(city,state,*,run_id,observe):
            capture=source_capture(city)
            for query in capture['queries']:
                observe({**query,'phase':'maps_query_finished'})
            return capture
        workflow=self.workflow(collector)
        run_id=str(uuid4())
        workflow.submit_batch(run_id,[self.cities['Bellevue']])
        real_submit=self.enrichment.submit
        expected=str(uuid5(UUID(run_id),'map-contacts'))
        def lose_reply(ids,**kwargs):
            with closing(self.database()) as db:
                self.assertEqual(tuple(db.execute('SELECT phase,contact_job FROM dashboard_map_tasks WHERE id=?',(run_id,)).fetchone()),
                                 ('saving_results',expected))
            self.assertEqual(real_submit(ids,**kwargs),expected)
            raise RuntimeError('contact job reply lost')
        with patch.object(self.enrichment,'submit',side_effect=lose_reply):
            workflow.process_one()
        self.assertEqual(self.state(workflow,run_id)['status'],'failed')
        merchant=workflow.merchants(run_id)[0]['id']
        self.assertEqual(real_submit([merchant],job_id=expected),expected)
        with closing(self.enrichment._db()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM enrichment_items').fetchone()[0],1)
        restarted=self.workflow(lambda *_a,**_kw:self.fail('must not collect'))
        self.assertFalse(restarted.process_one())
        preview=restarted.run_receipts(run_id)
        self.assertEqual(preview['recovery']['state'],'available')
        self.assertEqual(preview['saved_count'],1)
        with closing(self.enrichment._db()) as db:
            self.assertEqual(db.execute('SELECT count(*) FROM enrichment_jobs').fetchone()[0],1)
        self.assertFalse(restarted.recover_saved(run_id))
        self.assertFalse(restarted.recover_saved(run_id))
        self.finish_contacts(restarted)
        self.assertEqual(self.state(restarted,run_id)['status'],'finished')
        self.assertEqual(restarted.run_receipts(run_id)['recovery']['state'],'finished')
        self.assertTrue(restarted.pause_file.exists())
        with closing(self.enrichment._db()) as db:
            self.assertEqual(db.execute('SELECT job_id FROM enrichment_items').fetchall()[0][0],expected)

    def test_time_budget_requires_all_observed_candidates_accounted_for(self):
        from maps_workflow import MapsWorkflow
        capture=source_capture(status='partial',terminal_evidence='unconfirmed')
        query=capture['queries'][0]
        run=capture['query_runs'][0]
        for row in (query,run):
            row.update(stop_reason='time_budget_limit',error='TIME_BUDGET_REACHED')
        capture['errors']=[{'query_family':query['query_family'],'error':query['error']}]
        MapsWorkflow._validate_capture(capture)
        run['list_candidates']+=1
        with self.assertRaises(RuntimeError):
            MapsWorkflow._validate_capture(capture)

    def test_map_error_keeps_partial_merchants_and_blocks_next_city(self):
        calls = []
        def collect(city, state, **kwargs):
            calls.append(city)
            return source_capture(city, status="network_error", terminal_evidence="unconfirmed", error="connection reset after one merchant")
        workflow = self.workflow(collect)
        first = str(uuid4())
        workflow.submit_batch(first, [self.cities["Bellevue"], self.cities["Redmond"]])
        workflow.process_one()
        self.assertEqual(self.state(workflow, first)["status"], "failed")
        self.assertEqual(len(workflow.merchants(first)), 1)
        workflow.process_one()
        self.assertEqual(calls, ["Bellevue"])
        other = next(row for row in workflow.snapshot(True)["runs"] if row["id"] != first)
        self.assertEqual(other["status"], "queued")

    def test_budget_sample_is_labelled_and_does_not_claim_city_exhaustion(self):
        workflow = self.workflow(lambda city, state, **kwargs: source_capture(city, status="partial", terminal_evidence="unconfirmed"))
        run_id = str(uuid4())
        workflow.submit_batch(run_id, [self.cities["Bellevue"]])
        workflow.process_one()
        self.finish_contacts(workflow)
        row = self.state(workflow, run_id)
        self.assertEqual(row["status"], "finished")
        self.assertTrue(row.get("coverage"))
        with closing(self.database()) as db:
            self.assertNotEqual(db.execute("SELECT status FROM retail_city_queue WHERE city='Bellevue' AND state='WA'").fetchone()[0], "search_matrix_exhausted")

    def test_submission_is_idempotent_and_rejects_changed_city_selection(self):
        workflow = self.workflow(lambda city, state, **kwargs: source_capture(city))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"]])
        workflow.submit_batch(request_id, [self.cities["Bellevue"]])
        self.assertEqual(len(workflow.snapshot(True)["runs"]), 1)
        with self.assertRaises(ValueError):
            workflow.submit_batch(request_id, [self.cities["Redmond"]])

    def test_old_running_receipt_is_interrupted_not_completed_or_replayed(self):
        calls = []
        workflow = self.workflow(lambda city, state, **kwargs: calls.append(city) or source_capture(city))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"]])
        with closing(self.database()) as db, db:
            db.execute("UPDATE dashboard_map_tasks SET status='running',instance='previous-process',phase='maps',updated_at='2026-01-01T00:00:00Z' WHERE id=?", (request_id,))
        row = self.state(workflow, request_id)
        self.assertEqual(row["status"], "interrupted")
        workflow.process_one()
        self.assertEqual(calls, [])
        self.assertNotEqual(self.state(workflow, request_id)["status"], "finished")

    def test_failed_partial_capture_cannot_be_replayed_or_skipped(self):
        calls = []
        def collect(city, state, **kwargs):
            calls.append(city)
            return source_capture(city, status="network_error" if len(calls) == 1 else "ok",
                                  terminal_evidence="unconfirmed" if len(calls) == 1 else "end_of_list",
                                  error="connection reset" if len(calls) == 1 else "")
        workflow = self.workflow(collect)
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"]])
        workflow.process_one()
        saved_id = workflow.merchants(request_id)[0]["id"]
        with closing(self.database()) as db:
            failed_receipt = dict(db.execute("SELECT * FROM job_runs WHERE run_id=?", (request_id,)).fetchone())
        with self.assertRaises(ValueError):
            workflow.retry(request_id)
        with self.assertRaises(ValueError):
            workflow.skip_saved_conflict(request_id)
        self.assertFalse(workflow.process_one())
        self.assertEqual(calls, ["Bellevue"])
        self.assertEqual([row["id"] for row in workflow.merchants(request_id)], [saved_id])
        with closing(self.database()) as db:
            self.assertEqual(dict(db.execute("SELECT * FROM job_runs WHERE run_id=?", (request_id,)).fetchone()),failed_receipt)

    def test_confirmed_zero_results_can_finish_without_contact_work(self):
        workflow = self.workflow(lambda city, state, **kwargs: source_capture(city, results=[], terminal_evidence="no_results"))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"]])
        workflow.process_one()
        workflow.process_one()
        self.assertEqual(self.state(workflow, request_id)["status"], "finished")
        self.assertEqual(workflow.merchants(request_id), [])
        self.assertEqual(self.enrichment.snapshot()["total"], 0)

    def test_verification_and_unconfirmed_empty_results_never_finish(self):
        for case, status in [("verification", "access_blocked"), ("unconfirmed_empty", "ok"),
                             ("partial_without_budget", "partial")]:
            with self.subTest(case=case):
                captures = []
                def collect(city, state, **kwargs):
                    captures.append(city)
                    raw = source_capture(city, results=[], status=status, terminal_evidence="unconfirmed",
                                         error="CAPTCHA_OR_VERIFICATION_DETECTED" if case == "verification" else "")
                    if case == "partial_without_budget":
                        raw["queries"][0]["stop_reason"] = "unknown"
                    return raw
                workflow = self.workflow(collect)
                request_id = str(uuid4())
                # Each subcase uses a different target to keep their queues independent.
                with tempfile.TemporaryDirectory(prefix="rokt-map-invalid-test-") as folder:
                    tasks = InventoryTasks(Path(folder) / "inventory")
                    MailPreview(tasks.path, store=Path(folder) / "contacts")
                    enrichment = MerchantEnrichment(tasks.path, Path(folder) / "evidence.sqlite3")
                    from maps_workflow import MapsWorkflow
                    isolated = MapsWorkflow(tasks, enrichment, collector=collect)
                    isolated.submit_batch(request_id, [self.cities["Bellevue"]])
                    isolated.process_one()
                    isolated.process_one()
                    self.assertEqual(self.state(isolated, request_id)["status"], "failed")
                    self.assertEqual(captures, ["Bellevue"])
                bd_db.DB_PATH = str(self.tasks.path)

    def test_zero_merchant_contact_phase_resumes_after_process_boundary(self):
        workflow = self.workflow(lambda city, state, **kwargs: source_capture(city, results=[], terminal_evidence="no_results"))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"]])
        with patch.object(workflow, "_check_contacts", return_value=False):
            workflow.process_one()
        with closing(self.database()) as db:
            self.assertEqual(db.execute("SELECT contact_job FROM dashboard_map_tasks WHERE id=?", (request_id,)).fetchone()[0], "")
        workflow.process_one()
        self.assertEqual(self.state(workflow, request_id)["status"], "finished")

    def test_contact_receipt_read_error_fails_task_and_keeps_saved_merchants(self):
        workflow = self.workflow(lambda city, state, **kwargs: source_capture(city))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"]])
        workflow.process_one()
        with patch.object(self.enrichment, "snapshot", side_effect=sqlite3.OperationalError("audit contact receipt read failed")):
            workflow.process_one()
        self.assertEqual(self.state(workflow, request_id)["status"], "failed")
        self.assertEqual(len(workflow.merchants(request_id)), 1)

    def test_missing_native_receipt_rolls_back_task_completion(self):
        workflow = self.workflow(lambda city, state, **kwargs: source_capture(city))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"]])
        workflow.process_one()
        self.enrichment.run_pending(limit=20)
        with closing(self.database()) as db, db:
            db.execute("DELETE FROM job_runs WHERE run_id=?", (request_id,))
        workflow.process_one()
        self.assertEqual(self.state(workflow, request_id)["status"], "failed")
        with closing(self.database()) as db:
            self.assertIsNone(db.execute("SELECT finished_at FROM dashboard_map_tasks WHERE id=?", (request_id,)).fetchone()[0])

    def test_forged_finished_task_does_not_advance_without_exact_receipt(self):
        calls = []
        workflow = self.workflow(lambda city, state, **kwargs: calls.append(city) or source_capture(city))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"], self.cities["Redmond"]])
        with closing(self.database()) as db, db:
            db.execute("UPDATE dashboard_map_tasks SET status='finished',finished_at='2026-12-01T00:00:00Z' WHERE id=?", (request_id,))
        self.assertEqual(self.state(workflow, request_id)["status"], "interrupted")
        workflow.process_one()
        self.assertEqual(calls, [])

    def test_same_count_wrong_merchant_receipt_cannot_complete(self):
        workflow = self.workflow(lambda city, state, **kwargs: source_capture(city))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"]])
        workflow.process_one()
        with patch.object(self.enrichment, "snapshot", return_value={"total": 1, "items": [{"merchant_id": 9999, "state": "complete"}], "counts": {"complete": 1}}):
            workflow.process_one()
        self.assertEqual(self.state(workflow, request_id)["status"], "failed")

    def test_saved_contact_access_failure_is_explicit_and_does_not_block_next_city(self):
        calls = []
        workflow = self.workflow(lambda city, state, **kwargs: calls.append(city) or source_capture(city))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"], self.cities["Redmond"]])
        workflow.process_one()
        self.enrichment._observe = lambda subject, hints: {"search": {"blocked": True}, "pages": []}
        self.enrichment.run_pending(limit=20)
        workflow.process_one()
        row = self.state(workflow, request_id)
        self.assertEqual(row["status"], "finished")
        self.assertEqual(row["stage_summary"]["contacts"].get("access_blocked"), 1)
        self.assertFalse(row["stage_summary"]["contacts"].get("complete"))
        workflow.process_one()
        self.assertEqual(calls, ["Bellevue", "Redmond"])

    def test_retryable_contact_errors_wait_but_saved_exhaustion_allows_next_city(self):
        calls = []
        workflow = self.workflow(lambda city, state, **kwargs: calls.append(city) or source_capture(city))
        request_id = str(uuid4())
        workflow.submit_batch(request_id, [self.cities["Bellevue"], self.cities["Redmond"]])
        workflow.process_one()
        self.enrichment._observe = lambda subject, hints: {"error": "audit network timeout"}
        self.enrichment.run_pending(limit=20)
        workflow.process_one()
        self.assertEqual(self.state(workflow, request_id)["status"], "running")
        self.assertEqual(calls, ["Bellevue"])
        with closing(self.enrichment._db()) as db, db:
            db.execute("UPDATE enrichment_items SET attempts=? WHERE state='network_error'", (self.enrichment.max_attempts,))
        workflow.process_one()
        row = self.state(workflow, request_id)
        self.assertEqual(row["status"], "finished")
        self.assertEqual(row["stage_summary"]["contacts"].get("network_error"), 1)
        workflow.process_one()
        self.assertEqual(calls, ["Bellevue", "Redmond"])

    def test_live_license_and_maps_queries_keep_source_membership_separate_for_same_city(self):
        # live=True selects license semantics only. No Inventory worker or
        # network collector is ever started; every row stays in this temp root.
        self.tasks = InventoryTasks(self.root / "live-inventory", live=True)
        self.contacts = MailPreview(self.tasks.path, store=self.root / "live-contacts")
        self.enrichment = MerchantEnrichment(self.tasks.path, self.root / "live-evidence.sqlite3")
        legacy_id, legacy_merchant, raw, city_before, receipt_before = self.legacy_city()
        pending = map_merchant(name="Maple Toy Store", key="map-only-pending", address="456 Maple Street")
        pending["website"] = ""
        rejected = map_merchant(name="Closed Gift Store", key="map-only-rejected", address="789 Maple Street")
        rejected["business_status"] = "CLOSED_PERMANENTLY"
        workflow = self.workflow(lambda city, state, **kwargs: source_capture(city, results=[pending, rejected]))
        maps_id = str(uuid4())
        workflow.submit_batch(maps_id, [self.cities["Bellevue"]])
        workflow.process_one()

        legacy_summary = next(row for row in self.tasks.snapshot(summary_only=True)["runs"] if row["id"] == legacy_id)
        self.assertEqual((legacy_summary["count"], legacy_summary["incomplete"], legacy_summary["excluded"]), (1, 1, 0))
        self.assertEqual(legacy_summary["status"], "finished")
        legacy_names = next(row for row in self.tasks.snapshot()["runs"] if row["id"] == legacy_id)["merchants"]
        self.assertEqual(legacy_names, ["Cedar Toys"])
        self.assertEqual([row["id"] for row in self.tasks.merchants(legacy_id)], [legacy_merchant])

        maps_summary = self.state(workflow, maps_id)
        self.assertEqual((maps_summary["count"], maps_summary["incomplete"], maps_summary["excluded"]), (2, 1, 1))
        maps_rows = workflow.merchants(maps_id)
        self.assertEqual({row["business_name"] for row in maps_rows}, {"Maple Toy Store", "Closed Gift Store"})
        self.assertTrue(all(row["provider"] == "browser_maps" for row in maps_rows))
        self.assertNotIn(legacy_merchant, {row["id"] for row in maps_rows})
        with closing(self.database()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM lead_discovery_results WHERE active_city_id=?", (city_before["id"],)).fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT city_id FROM dashboard_map_tasks WHERE id=?", (maps_id,)).fetchone()[0], city_before["id"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM dashboard_map_members WHERE run_id=?", (maps_id,)).fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT raw_payload_json FROM lead_discovery_results WHERE id=?", (legacy_merchant,)).fetchone()[0], raw)
            self.assertEqual(dict(db.execute("SELECT * FROM retail_city_queue WHERE id=?", (city_before["id"],)).fetchone()), city_before)
            self.assertEqual(dict(db.execute("SELECT * FROM job_runs WHERE run_id=?", (legacy_id,)).fetchone()), receipt_before)


if __name__ == "__main__":
    unittest.main()

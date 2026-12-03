import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

from maps_discovery import place_identity
from maps_workflow import MapsWorkflow


def capture_for(family):
    url='https://www.google.com/maps/place/Example/data=!1s0x1:0x2'
    identity=place_identity(url)
    raw={'business_name':'Example','maps_url':url,'detail_status':'parse_incomplete',
         'detail_error':'DETAIL_IDENTITY_FIELDS_MISSING','detail_navigation':{'http_status':200}}
    result={'provider_result_id':identity,'business_name':'Example'}
    query={'query':family+' Test WA','query_family':family,'status':'partial',
           'error':'DETAIL_IDENTITY_FIELDS_MISSING','results_count':1,
           'stop_reason':'detail_parse_incomplete','terminal_evidence':'unconfirmed','snapshot_id':'snapshot'}
    run={**query,'navigation':{'http_status':200},'list_candidates':1,'max_results':1,
         'raw_observations':[raw],'results':[result]}
    value={'status':'partial','errors':[{'query_family':family,'error':query['error']}],
           'queries':[query],'query_runs':[run],'requested_families':[family],'executed_family_count':1}
    return value,{'result_json':json.dumps(result),'validation_status':'location_review'}


class CategoryReview(unittest.TestCase):
    def test_contact_retry_exhaustion_finishes_and_pauses_next_city(self):
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'fixture.sqlite3'
            with closing(sqlite3.connect(path)) as db, db:
                db.executescript("""CREATE TABLE dashboard_map_tasks(id TEXT,status TEXT,phase TEXT,finished_at TEXT,updated_at TEXT);
                    CREATE TABLE dashboard_map_members(run_id TEXT,merchant_id INTEGER,validation_status TEXT);
                    CREATE TABLE job_runs(run_id TEXT,stage TEXT,status TEXT,finished_at TEXT,stop_reason TEXT,actual INTEGER);
                    INSERT INTO dashboard_map_tasks VALUES('one','running','contact_checks',NULL,NULL);
                    INSERT INTO dashboard_map_members VALUES('one',1,'website_lookup_pending'),('one',2,'website_lookup_pending');
                    INSERT INTO job_runs VALUES('one','inventory_maps','running',NULL,NULL,NULL);""")
            workflow=MapsWorkflow.__new__(MapsWorkflow)
            workflow._db=lambda:sqlite3.connect(path)
            workflow._queue_head=lambda db:None
            workflow._batches=lambda db:{}
            workflow.pause_file=Path(folder)/'queue-paused'
            items=[{'merchant_id':1,'state':'complete','result':{}},
                   {'merchant_id':2,'state':'network_error','retryable':True,'result':{'error':'network timeout'}}]
            workflow.enrichment=SimpleNamespace(snapshot=lambda _: {'items':items,'total':2,'counts':{}})
            task={'id':'one','contact_job':'job'}
            self.assertFalse(workflow._check_contacts(task))
            self.assertFalse(workflow.pause_file.exists())
            items[1]['retryable']=False
            self.assertTrue(workflow._check_contacts(task))
            self.assertTrue(workflow.pause_file.exists())
            self.assertEqual(items[1]['result']['error'],'network timeout')
            with closing(sqlite3.connect(path)) as db:
                self.assertEqual(db.execute('SELECT status FROM dashboard_map_tasks').fetchone()[0],'finished')

    def test_unidentified_record_is_retained_only_when_query_is_accounted_for(self):
        capture,member=capture_for('book store');q=capture['queries'][0];r=capture['query_runs'][0]
        missing={'business_name':'','maps_url':'','detail_status':'parse_incomplete','detail_navigation':{'http_status':200}}
        error='DETAIL_IDENTITY_FIELDS_MISSING; MAPS_PLACE_URL_OR_NAME_MISSING'
        q['error']=error;r['error']=error;r['list_candidates']=2;r['max_results']=2
        r['raw_observations'].append(missing);r['rejected_records']=[{'reason':'MAPS_PLACE_URL_OR_NAME_MISSING','raw_record':missing}]
        capture['errors']=[{'query_family':'book store','error':error}]
        MapsWorkflow._validate_capture(capture)
        outcome=MapsWorkflow._category_receipts(capture,[member])[0]
        self.assertTrue(any(x['reason']=='MAPS_PLACE_URL_OR_NAME_MISSING' for x in outcome['review_records']))
        r['navigation']['http_status']=None
        with self.assertRaises(RuntimeError):MapsWorkflow._validate_capture(capture)

    def test_saved_alias_requires_unique_full_business_identity(self):
        capture,_=capture_for('gift shop')
        result={'provider_result_id':'observation','business_name':'Example Books',
                'formatted_address':'401 Main St, Sultan, WA 98294','city':'Sultan','state':'WA'}
        capture['errors']=[]
        query=capture['queries'][0];query.update(status='partial',error='',stop_reason='result_limit')
        run=capture['query_runs'][0];run.update(status='partial',error='',stop_reason='result_limit',
            results=[result],raw_observations=[{'detail_status':'ok','detail_navigation':{'http_status':200}}])
        member={'result_json':json.dumps({**result,'provider_result_id':'place-id'}),'validation_status':'website_lookup_pending'}
        with self.assertRaises(RuntimeError):MapsWorkflow._category_receipts(capture,[member])
        conflict={'result_json':json.dumps(result)}
        self.assertEqual(MapsWorkflow._category_receipts(capture,[member],[conflict])[0]['saved'],1)
        for change in ({'formatted_address':'402 Main St, Sultan, WA 98294'}, {'city':''}):
            other={'result_json':json.dumps({**result,**change,'provider_result_id':'place-id'}),'validation_status':'website_lookup_pending'}
            with self.assertRaises(RuntimeError):MapsWorkflow._category_receipts(capture,[other])
        with self.assertRaises(RuntimeError):MapsWorkflow._category_receipts(capture,[member,member])

    def test_same_rule_for_each_family_and_saved_review(self):
        for family in ('toy store','book store','gift shop'):
            with self.subTest(family=family):
                capture,member=capture_for(family)
                MapsWorkflow._validate_capture(capture)
                outcome=MapsWorkflow._category_receipts(capture,[member])[0]
                self.assertEqual((outcome['returned'],outcome['saved']),(1,1))
                self.assertEqual(outcome['review_records'][0]['reason'],'DETAIL_IDENTITY_FIELDS_MISSING')
                member['validation_status']='website_lookup_pending'
                with self.assertRaises(RuntimeError):MapsWorkflow._category_receipts(capture,[member])

    def test_missing_evidence_or_other_failures_stay_blocked(self):
        original,member=capture_for('gift shop')
        for change in ('navigation','detail','count','error','family'):
            value=copy.deepcopy(original)
            if change=='navigation':value['query_runs'][0]['navigation']['http_status']=None
            if change=='detail':value['query_runs'][0]['raw_observations'][0]['detail_navigation']['http_status']=None
            if change=='count':value['query_runs'][0]['list_candidates']=2
            if change=='error':value['queries'][0]['error']='VERIFICATION_REQUIRED'
            if change=='family':value['executed_family_count']=0
            with self.subTest(change=change),self.assertRaises(RuntimeError):MapsWorkflow._validate_capture(value)
        with self.assertRaises(RuntimeError):MapsWorkflow._category_receipts(original,[])

    def test_claimed_empty_result_requires_actual_response(self):
        capture,_=capture_for('book store')
        q=capture['queries'][0];r=capture['query_runs'][0]
        q.update(status='ok',error='',results_count=0,stop_reason='no_results',terminal_evidence='no_results')
        r.update(status='ok',error='',list_candidates=0,raw_observations=[],results=[],stop_reason='no_results',terminal_evidence='no_results')
        capture.update(status='ok',errors=[])
        self.assertEqual(MapsWorkflow._category_receipts(capture,[])[0]['saved'],0)
        r['navigation']['http_status']=None
        with self.assertRaises(RuntimeError):MapsWorkflow._category_receipts(capture,[])


if __name__=='__main__':unittest.main()

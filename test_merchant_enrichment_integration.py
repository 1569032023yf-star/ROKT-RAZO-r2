"""Local integration checks. No public network or message transport is used."""
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.error import HTTPError
from urllib.request import Request, build_opener, HTTPCookieProcessor
from http.cookiejar import CookieJar
from uuid import uuid4
import json
import tempfile
import time
import unittest
from unittest.mock import patch

from inventory_tasks import InventoryTasks, bd_db, places
from merchant_enrichment import MerchantEnrichment, assess
from preview import preview_handler, Dashboard, offline


class EnrichmentIntegration(unittest.TestCase):
    def test_queue_auth_evidence_and_manual_fields(self):
        original_path=bd_db.DB_PATH
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder)
            tasks=InventoryTasks(root/'inventory')
            run_id=str(uuid4())
            city=next(p for p in places.load() if p['name']=='Bellevue' and p['state']=='WA')
            tasks.submit_batch(run_id,[city['id']])
            worker=Thread(target=tasks.work,daemon=True)
            worker.start()
            try:
                end=time.monotonic()+15
                while tasks.snapshot()['runs'][0]['status']!='finished' and time.monotonic()<end:
                    time.sleep(.05)
                self.assertEqual(tasks.snapshot()['runs'][0]['status'],'finished')
            finally:
                tasks.stop.set();worker.join(5)
            enrichment=MerchantEnrichment(tasks.path,root/'evidence.sqlite3')
            dashboard=Dashboard(root/'dashboard',tasks.path,reader=offline)
            server=ThreadingHTTPServer(('127.0.0.1',0),preview_handler(dashboard,tasks,enrichment))
            thread=Thread(target=server.serve_forever,daemon=True);thread.start()
            base='http://127.0.0.1:'+str(server.server_address[1])
            client=build_opener(HTTPCookieProcessor(CookieJar()))
            def call(path,body=None,token=True):
                headers={}
                if body is not None:
                    headers={'Content-Type':'application/json','Origin':base}
                    if token: headers['X-Dashboard-Token']=dashboard.csrf
                request=Request(base+path,data=json.dumps(body).encode() if body is not None else None,headers=headers)
                with client.open(request) as response:return json.load(response)
            try:
                with self.assertRaises(HTTPError) as denied:
                    call('/api/enrichment')
                self.assertEqual(denied.exception.code,403)
                with client.open(base+'/') as home:
                    cookie_name=home.headers['Set-Cookie'].split('=',1)[0]
                self.assertEqual(cookie_name,'rokt_workbench_session_'+str(server.server_address[1]))
                self.assertNotEqual(cookie_name,'dashboard_session')
                merchants=call('/api/queue/'+run_id)
                merchant=merchants[0];key=merchant['id']
                with self.assertRaises(HTTPError) as denied:
                    call('/api/enrichment',{'merchants':[key]},token=False)
                self.assertEqual(denied.exception.code,403)
                first=call('/api/enrichment',{'merchants':[key]})
                second=call('/api/enrichment',{'merchants':[key]})
                self.assertEqual(first['items'][0]['job_id'],second['items'][0]['job_id'])
                def observe(subject,hints):
                    return {'hinted':False,'pages':[{'url':'https://bellevuetesttoyshop.example/contact',
                        'status':200,'title':subject['business_name'],
                        'text':subject['business_name']+' Bellevue 1 Fixture Street Contact info@bellevuetesttoyshop.example'}]}
                enrichment._observe=observe
                enrichment.run_pending(limit=1)
                detail=call('/api/contact/'+str(key))
                self.assertEqual(detail['email'],'info@bellevuetesttoyshop.example')
                self.assertEqual(detail['website'],'https://bellevuetesttoyshop.example/')
                self.assertTrue(detail['public_email_saved'])
                self.assertEqual(detail['enrichment']['state'],'complete')
                self.assertTrue(detail['enrichment']['result']['evidence'])
                # The explicit local preview uses the already saved lookup evidence.
                plan=call('/api/mail-plans',{'id':str(uuid4()),'merchants':[key]})
                saved=next(item for item in call('/api/mail-plans') if item['id']==plan['id'])
                self.assertEqual(saved['entries'][0]['to'],detail['email'])
                manual={k:detail[k] for k in ('id','version','email','website','notes','wecom','stage')}
                manual.update(email='manual@example.org',website='https://manual.example.org/',notes='keep this manual entry')
                call('/api/contact',manual)
                detail=call('/api/contact/'+str(key))
                self.assertEqual(detail['email'],'manual@example.org')
                self.assertEqual(detail['notes'],'keep this manual entry')
                self.assertEqual(detail['enrichment']['result']['email'],'info@bellevuetesttoyshop.example')
                with self.assertRaises(HTTPError) as invalid:
                    call('/api/enrichment',{'merchants':[False]})
                self.assertEqual(invalid.exception.code,400)
                map_request={'request_id':str(uuid4()),'place_ids':[city['id']],
                             'source':'browser_maps','limit_per_query':1}
                combined=call('/api/queue',map_request)
                self.assertEqual({r['source'] for r in combined['runs']},{'browser_maps','seattle_active_licenses'})
                mapped=next(r for r in combined['runs'] if r['source']=='browser_maps')
                self.assertEqual(mapped['limit_per_query'],1)
                self.assertEqual(mapped['city_id'],next(r for r in combined['runs'] if r['source']=='seattle_active_licenses')['city_id'])
                call('/api/queue',map_request)
                with self.assertRaises(HTTPError) as changed:
                    call('/api/queue',{**map_request,'limit_per_query':2})
                self.assertEqual(changed.exception.code,400)
                # A newer in-flight attempt stays visible alongside older verified
                # fields; a retry through the old task cannot create a duplicate.
                active=str(uuid4())
                with closing(enrichment._db()) as evidence, evidence:
                    evidence.execute("INSERT INTO enrichment_jobs VALUES(?,datetime('now'))",(active,))
                    evidence.execute("INSERT INTO enrichment_items(job_id,merchant_id,state,updated_at,hints_json) VALUES(?,?,'running',datetime('now'), '[]')",(active,key))
                    evidence.execute("INSERT INTO enrichment_membership VALUES(?,?,?)",(active,active,key))
                item=call('/api/enrichment')['items'][0]
                self.assertEqual(item['job_id'],active)
                self.assertEqual(item['state'],'running')
                self.assertTrue(item['result']['retained_verified_result'])
                self.assertEqual(item['result']['last_attempt']['state'],'running')
                self.assertEqual(item['result']['email'],'info@bellevuetesttoyshop.example')
                with self.assertRaises(ValueError):
                    enrichment.retry(first['items'][0]['job_id'],key)
                with closing(enrichment._db()) as evidence, evidence:
                    evidence.execute("UPDATE enrichment_items SET state='network_error',next_attempt=0,attempts=1 WHERE job_id=?",(active,))
                self.assertEqual(enrichment.run_pending(limit=1),[])
                enrichment.retry(active,key)
                self.assertEqual(enrichment.run_pending(limit=1)[0]['state'],'complete')
            finally:
                server.shutdown();thread.join(5);server.server_close()
        bd_db.DB_PATH=original_path

    def test_visible_mailto_store_alias_is_extracted_with_evidence(self):
        subject={'business_name':'Ravenna Cedar Place Books','city':'Seattle','phone':'2065550140','formatted_address':'123 Fixture Street'}
        page={'url':'https://www.cedarplacebooks.example/contact','status':200,
              'text':'Ravenna Cedar Place Books Seattle Contact our store',
              'email_links':[{'href':'mailto:ravennastaff@cedarplacebooks.example?subject=Hello','text':'Email the Ravenna store','visible':True}]}
        result=assess(subject,{'hinted':True,'pages':[page]})
        self.assertEqual(result['state'],'complete')
        self.assertEqual(result['email'],'ravennastaff@cedarplacebooks.example')
        self.assertEqual(result['evidence'][-1]['method'],'visible_mailto_link')
        page['email_links'][0]['visible']=False
        self.assertEqual(assess(subject,{'pages':[page]})['state'],'no_public_email')
        page['email_links']=[{'href':'mailto:alex@cedarplacebooks.example','text':'Personal contact','visible':True}]
        self.assertEqual(assess(subject,{'pages':[page]})['state'],'no_public_email')

    def test_failed_contact_page_is_not_reported_as_no_email(self):
        subject={'business_name':'Cedar Toys','city':'Bellevue','phone':'4255550100','formatted_address':'123 Main Street'}
        home={'url':'https://cedartoys.example/','status':200,'text':'Cedar Toys Bellevue 123 Main Street Contact our store'}
        blocked={'url':'https://challenge.example/','requested_url':'https://cedartoys.example/contact','blocked':True,'text':'Verify you are human'}
        result=assess(subject,{'pages':[home,blocked]})
        self.assertEqual(result['state'],'access_blocked')
        self.assertEqual(result['website'],'https://cedartoys.example/')
        failed={'url':'chrome-error://chromewebdata/','requested_url':'https://cedartoys.example/contact','error':'connection closed'}
        self.assertEqual(assess(subject,{'pages':[home,failed]})['state'],'network_error')
        unrelated={'url':'https://unrelated.example/','blocked':True}
        self.assertEqual(assess(subject,{'pages':[home,unrelated]})['state'],'no_public_email')

    def test_missing_website_uses_map_identity_before_official_email_scan(self):
        service=MerchantEnrichment.__new__(MerchantEnrichment)
        service.timeout_seconds=18;service.path=Path('/tmp/fixture-email-evidence.sqlite3')
        subject={'id':9,'business_name':'Cedar Toys','city':'Bellevue','state':'WA','phone':'4255550100','formatted_address':'123 Main Street'}
        lookup={'state':'resolved','hints':['https://cedartoys.example/'],'evidence':[{'field':'website','value':'https://cedartoys.example/','url':'https://www.google.com/maps/place/CedarToys/'}]}
        runtime={'error':'','node':'fixture-node','module':'fixture-module','executable':''}
        observation={'pages':[{'url':'https://cedartoys.example/contact','status':200,'text':'Cedar Toys Bellevue 123 Main Street Contact info@cedartoys.example'}]}
        execution={'status':'completed','timed_out':False,'stdout':json.dumps(observation),'stderr':''}
        with patch('merchant_enrichment.resolve_browser_runtime',return_value=runtime),patch('merchant_map_lookup.resolve_map_website',return_value=lookup) as maps,patch('merchant_enrichment.run_browser_script',return_value=execution) as browser:
            actual=service._observe(subject,[])
        maps.assert_called_once()
        self.assertEqual(browser.call_args.args[1]['hints'],lookup['hints'])
        self.assertLessEqual(browser.call_args.args[3],180)
        result=assess(subject,actual)
        self.assertEqual(result['method'],'maps_website_discovery')
        self.assertEqual(result['email'],'info@cedartoys.example')
        self.assertTrue(any(e['url'].startswith('https://www.google.com/maps/place/') for e in result['evidence']))
        with patch('merchant_enrichment.resolve_browser_runtime',return_value=runtime),patch('merchant_map_lookup.resolve_map_website') as maps,patch('merchant_enrichment.run_browser_script',return_value=execution):
            service._observe(subject,['https://cedartoys.example/'])
        maps.assert_not_called()

    def test_unread_map_source_is_not_reported_as_no_website(self):
        subject={'business_name':'Cedar Toys','city':'Bellevue'}
        result=assess(subject,{'pages':[],'map_lookup':{'state':'network_error','error':'map was not rendered'}})
        self.assertEqual(result['state'],'network_error')
        self.assertNotEqual(result['state'],'not_found')

    def test_unverified_identity_and_search_restriction(self):
        subject={'business_name':'Test Toy Shop','city':'Bellevue','phone':'4255550100','formatted_address':'123 Main Street'}
        value=assess(subject,{'search':{'blocked':True},'pages':[]})
        self.assertEqual(value['state'],'access_blocked')
        value=assess(subject,{'pages':[{'url':'https://unrelated.example/','status':200,'text':'Test Toy Shop Seattle hello@unrelated.example'}]})
        self.assertEqual(value['state'],'identity_review')
        self.assertFalse(value['email'])


if __name__=='__main__': unittest.main()

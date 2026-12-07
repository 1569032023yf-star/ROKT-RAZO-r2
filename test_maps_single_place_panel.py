"""Offline regression for a real Maps single panel retaining /maps/search/."""
from copy import deepcopy
import json
import shutil
import subprocess
import unittest

from maps_discovery import _MAPS_BROWSER,canonical_place_url,normalize_result


class SinglePlacePanelTests(unittest.TestCase):
    url='https://www.google.com/maps/search/PAPER%20BOAT%20BOOKSELLERS%20Seattle%20WA?hl=en'

    def raw(self):
        return {'business_name':'Paper Boat Booksellers','maps_url':self.url,'source_url_kind':'single_place_search_panel',
            'source_url_verified':True,'detail_status':'ok','detail_navigation':{'http_status':200,'url':self.url},
            'detail':{'title':'Paper Boat Booksellers','address':{'label':'Address: 4522 California Ave SW, Seattle, WA 98116'},
                'phone':{'label':'Phone: (206) 743-8283'},'authority':{'href':'https://www.paperboatbooksellers.com/'},'category':'Book store'}}

    def normalize(self,row):return normalize_result(row,'PAPER BOAT BOOKSELLERS Seattle WA','Seattle','WA')

    def test_search_url_requires_explicit_opt_in(self):
        self.assertEqual(canonical_place_url(self.url),'')
        self.assertEqual(canonical_place_url(self.url,allow_single_search_panel=True),self.url)

    def test_reverified_single_panel_preserves_observed_url_and_field_evidence(self):
        result=self.normalize(self.raw())
        self.assertEqual(result.source_url,self.url)
        self.assertEqual(result.place_id,'')
        self.assertTrue(result.provider_result_id.startswith('google_maps_observation_sha256:'))
        self.assertEqual(result.raw_payload['source_url_kind'],'single_place_search_panel')
        self.assertTrue(result.raw_payload['source_url_verified'])
        self.assertEqual(result.raw_payload['city_match'],'matched')
        self.assertEqual(result.formatted_address,'4522 California Ave SW, Seattle, WA 98116')

    def test_unverified_query_panel_is_not_imported(self):
        raw=self.raw();raw['source_url_verified']=False
        self.assertIsNone(self.normalize(raw))

    def test_missing_identity_fields_do_not_turn_arbitrary_search_into_a_place(self):
        for field in ('title','address'):
            raw=self.raw();raw['detail'].pop(field)
            self.assertIsNone(self.normalize(raw))
        raw=self.raw();raw['detail'].pop('phone');raw['detail'].pop('authority')
        self.assertIsNone(self.normalize(raw))

    def test_fingerprint_changes_when_same_query_returns_another_address(self):
        first=self.raw();second=deepcopy(first)
        second['detail']['address']['label']='Address: 6040 California Ave SW, Seattle, WA 98136'
        self.assertNotEqual(self.normalize(first).provider_result_id,self.normalize(second).provider_result_id)

    def test_fingerprint_changes_when_same_query_returns_another_name(self):
        first=self.raw();second=deepcopy(first);second['business_name']='Another Bookstore';second['detail']['title']='Another Bookstore'
        self.assertNotEqual(self.normalize(first).provider_result_id,self.normalize(second).provider_result_id)

    def test_non_google_and_credential_urls_never_opt_in(self):
        for url in ['https://google.com.evil.test/maps/search/Books','https://user:pass@www.google.com/maps/search/Books']:
            self.assertEqual(canonical_place_url(url,allow_single_search_panel=True),'')

    @unittest.skipUnless(shutil.which('node'),'Pure Node source-selection check')
    def test_actual_js_detects_single_panel_without_list_or_permanent_url(self):
        functions=_MAPS_BROWSER[_MAPS_BROWSER.index('const mapsURL='):_MAPS_BROWSER.index('const text=async')]
        panel={'title':'Paper Boat Booksellers','address':'4522 California Ave SW, Seattle, WA 98116','phone':'(206) 743-8283','authority':'https://www.paperboatbooksellers.com/','visible_url':self.url,'canonical':'','og_url':''}
        script="const fs=require('fs'),vm=require('vm'),p=JSON.parse(fs.readFileSync(0,'utf8'));const c={URL};vm.runInNewContext(p.functions+';globalThis.pick=singlePlaceSource;',c);console.log(JSON.stringify(c.pick(p.panel)));"
        result=subprocess.run([shutil.which('node'),'-e',script],input=json.dumps({'functions':functions,'panel':panel}),text=True,capture_output=True,check=True,timeout=5)
        self.assertEqual(json.loads(result.stdout),{'url':self.url,'kind':'single_place_search_panel'})


if __name__=='__main__':unittest.main()

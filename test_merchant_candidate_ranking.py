"""Pure offline Node tests for the real embedded public-search ranking functions."""
import base64
import json
import shutil
import subprocess
import unittest

from merchant_enrichment import _BROWSER


@unittest.skipUnless(shutil.which('node'),'Node required for offline JavaScript ranking checks')
class CandidateRankingTests(unittest.TestCase):
    subject={'business_name':'RAVENNA THIRD PLACE BOOKS LLC','city':'Seattle','state':'WA'}
    official={'url':'https://thirdplacebooks.test/ravenna','title':'Ravenna | Third Place Books','snippet':'Third Place Books Ravenna, Seattle bookstore and public events.'}

    def invoke(self,rows,subject=None):
        # Execute the source functions themselves, without main(), Playwright,
        # DNS, browser startup or HTTP. safe() is declared but never invoked.
        functions=_BROWSER[_BROWSER.index('const blocked='):_BROWSER.index('async function main()')]
        script="const fs=require('fs'),vm=require('vm');const p=JSON.parse(fs.readFileSync(0,'utf8'));const c={URL,Buffer};vm.runInNewContext(p.functions+';globalThis.api={rankBusinessCandidates,businessSearchQuery};',c);console.log(JSON.stringify({query:c.api.businessSearchQuery(p.subject),...c.api.rankBusinessCandidates(p.subject,p.rows,3)}));"
        proc=subprocess.run([shutil.which('node'),'-e',script],input=json.dumps({'functions':functions,'subject':subject or self.subject,'rows':rows}),text=True,encoding='utf-8',capture_output=True,timeout=5,check=True)
        return json.loads(proc.stdout)

    def test_ravenna_regression_filters_first_three_and_ranks_official(self):
        result=self.invoke([
            {'url':'https://ravenna-school.test/login','title':'Ravenna Third Place Books','snippet':'Seattle'},
            {'url':'https://ravenna-hub.test/oauth2/authorize','title':'Ravenna admission','snippet':'Seattle school'},
            {'url':'https://en.wikipedia.org/wiki/Ravenna','title':'Ravenna','snippet':'Italian city'},
            self.official,
        ])
        self.assertEqual([x['url'] for x in result['candidates']],[self.official['url']])
        self.assertEqual(len(result['rejected']),3)

    def test_quoted_query_removes_only_legal_suffix(self):
        result=self.invoke([],{'business_name':'Third Place Books, Inc., LLC','city':'Seattle','state':'WA'})
        self.assertEqual(result['query'],'"Third Place Books" Seattle WA official website')

    def test_unrelated_ravenna_school_is_not_an_official_candidate(self):
        result=self.invoke([{'url':'https://ravenna-school.test/','title':'Ravenna High School','snippet':'Seattle admissions and homework'}])
        self.assertFalse(result['candidates'])
        self.assertEqual(result['rejected'][0]['reason'],'insufficient_business_name_match')

    def test_encyclopedia_and_marketplace_cannot_win_with_full_name(self):
        result=self.invoke([{'url':u,'title':'Ravenna Third Place Books Seattle','snippet':'Ravenna Third Place Books'} for u in ['https://en.wikipedia.org/wiki/Third_Place_Books','https://www.amazon.com/stores/thirdplacebooks','https://www.etsy.com/shop/thirdplacebooks']])
        self.assertFalse(result['candidates'])
        self.assertTrue(all(x['reason']=='encyclopedia_marketplace_or_directory' for x in result['rejected']))

    def test_real_business_name_rank_beats_partial_keyword_position(self):
        result=self.invoke([{'url':'https://ravenna.test/','title':'Ravenna history','snippet':'Third annual gathering at a place near Seattle.'},self.official])
        self.assertEqual(result['candidates'][0]['url'],self.official['url'])

    def test_same_domain_is_read_only_once_in_top_three(self):
        result=self.invoke([self.official,{**self.official,'url':'https://thirdplacebooks.test/contact','title':'Contact Third Place Books'}, {**self.official,'url':'https://thirdplacebooks.test/about'}])
        self.assertEqual(len(result['candidates']),1)
        self.assertTrue(any(x['reason']=='same_domain_lower_ranked' for x in result['rejected']))

    def test_authentication_and_checkout_even_on_matching_domain_are_excluded(self):
        result=self.invoke([{**self.official,'url':'https://thirdplacebooks.test/'+p} for p in ['login','signin','oauth2/authorize','auth','account','cart','checkout','auth%2Flogin']])
        self.assertFalse(result['candidates'])

    def test_bing_redirect_decodes_observed_url_without_guessing(self):
        target=self.official['url']
        encoded=base64.urlsafe_b64encode(target.encode()).decode().rstrip('=')
        result=self.invoke([{**self.official,'url':'https://www.bing.com/ck/a?u=a1'+encoded}])
        self.assertEqual(result['candidates'][0]['url'],target)

    def test_legacy_meeples_name_remains_discoverable(self):
        result=self.invoke([{'url':'https://meeplesgames.test/contact','title':'Meeples Games | Contact','snippet':'Seattle game store.'}],{'business_name':'MEEPLES GAMES','city':'Seattle','state':'WA'})
        self.assertEqual(len(result['candidates']),1)

    def capture_offline(self,body,capture_type='website'):
        functions=_BROWSER[_BROWSER.index('// BEGIN_PUBLIC_CANDIDATE_HELPERS'):_BROWSER.index('// END_PUBLIC_CANDIDATE_HELPERS')]
        capture=_BROWSER[_BROWSER.index(' const capture=async'):_BROWSER.index('\n let candidates=')]
        script=r'''const fs=require('fs'),vm=require('vm');const p=JSON.parse(fs.readFileSync(0,'utf8'));const logs=[];const fakePage={goto:async()=>{throw new Error('fixture navigation timeout')},locator:()=>({waitFor:async()=>{},innerText:async()=>p.body,evaluateAll:async()=>[]}),title:async()=>p.title||'Business contact',url:()=>p.actual_url||'https://business.test/contact',close:async()=>{}};const c={URL,Buffer,console:{log:x=>logs.push(JSON.parse(x))},input:{timeout_ms:5},context:{newPage:async()=>fakePage}};vm.runInNewContext(p.functions+';const safe=async()=>true;const safetyErrors=new Map();'+p.capture+';globalThis.runCapture=capture;',c);c.runCapture('https://business.test/contact',p.capture_type).then(result=>process.stdout.write(JSON.stringify({result,logs}))).catch(e=>{console.error(e);process.exitCode=1});'''
        proc=subprocess.run([shutil.which('node'),'-e',script],input=json.dumps({'functions':functions,'capture':capture,'body':body,'capture_type':capture_type}),text=True,encoding='utf-8',capture_output=True,timeout=5,check=True)
        return json.loads(proc.stdout)

    def test_timeout_preserves_real_visible_content_and_checkpoint_without_http200(self):
        body='Ravenna Third Place Books Seattle store contact and information. '*8
        out=self.capture_offline(body)
        self.assertNotIn('error',out['result'])
        self.assertEqual(out['result']['status'],0)
        self.assertFalse(out['result']['http_status_confirmed'])
        self.assertIn('navigation_warning',out['result'])
        self.assertEqual(out['result']['requested_url'],'https://business.test/contact')
        self.assertEqual(out['logs'][0]['checkpoint_page']['text'],body)

    def test_search_capture_is_never_a_website_checkpoint(self):
        out=self.capture_offline('Visible real search result title and business information. '*8,'search')
        self.assertEqual(out['result']['capture_type'],'search')
        self.assertFalse(out['logs'])

    def test_verification_is_not_recovered_as_usable_contact_content(self):
        out=self.capture_offline('Our systems detected unusual traffic. Please verify you are human. '*8)
        self.assertTrue(out['result']['blocked'])
        self.assertEqual(out['result']['status'],0)

    def test_browser_error_and_tiny_shell_do_not_recover_as_business_content(self):
        for body in ['Loading...','This site can\'t be reached ERR_NAME_NOT_RESOLVED. '*8]:
            with self.subTest(body=body[:20]):
                out=self.capture_offline(body)
                self.assertIn('error',out['result'])


if __name__=='__main__':unittest.main()

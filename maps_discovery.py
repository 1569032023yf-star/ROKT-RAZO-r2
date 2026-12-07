"""Public Google Maps discovery in a fresh, uncredentialed browser context.

Selectors and list/detail separation follow the review ZIP's BrowserMaps scraper.
This adapter keeps real identities, field evidence and bounded coverage distinct.
It never opens business websites, reads a user profile or writes a business DB.
"""
from __future__ import annotations

from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit, parse_qs
import hashlib
import ipaddress
import json
import re
import sys
import unicodedata
import uuid

ROOT = Path(__file__).resolve().parent
if str(ROOT / 'inventory_source') not in sys.path:
    sys.path.insert(0, str(ROOT / 'inventory_source'))
from discovery.models import PlaceSearchResult, ProviderPage
from browser_runtime import resolve_browser_runtime, run_browser_script

FAMILIES = ('toy store', 'book store', 'gift shop')

_MAPS_BROWSER = r'''
const fs=require('fs');const {chromium}=require(process.env.ROKT_PLAYWRIGHT_MODULE);
const input=JSON.parse(globalThis.__ROKT_INPUT__ || fs.readFileSync(0,'utf8'));
const deadline=Date.now()+input.budget_ms;
let browser,requests=0;const errors=[];
const timeout=()=>Math.max(500,Math.min(input.navigation_ms,deadline-Date.now()));
const blocked=t=>/unusual traffic|captcha|verify (you are|that you)|our systems have detected|access denied|异常流量|人机验证|安全验证/i.test(t);
const mapsURL=u=>{try{const x=new URL(u);return x.protocol==='https:'&&['www.google.com','maps.google.com','google.com'].includes(x.hostname)&&x.pathname.startsWith('/maps/place/')}catch{return false}};
const mapsSearchURL=u=>{try{const x=new URL(u);return x.protocol==='https:'&&!x.username&&!x.password&&['www.google.com','maps.google.com','google.com'].includes(x.hostname)&&x.pathname.startsWith('/maps/search/')&&x.pathname.length>'/maps/search/'.length}catch{return false}};
function singlePlaceSource(d){if(!d.title||!d.address||(!d.phone&&!d.authority))return null;for(const url of [d.visible_url,d.canonical,d.og_url])if(mapsURL(url))return {url,kind:'place_url'};if(mapsSearchURL(d.visible_url))return {url:d.visible_url,kind:'single_place_search_panel'};return null}
const text=async p=>{try{return (await p.locator('body').innerText({timeout:2000})).slice(0,45000)}catch{return ''}};
async function state(p){const t=await text(p);return {blocked:blocked(t)||/\/sorry\//.test(p.url()),consent:/consent\.google\./.test(p.url())||/Before you continue to Google|在继续前往 Google 之前/i.test(t.slice(0,3000)),text:t}}
async function go(p,u){requests++;try{const r=await p.goto(u,{waitUntil:'domcontentloaded',timeout:timeout()});return {http_status:r?.status(),url:p.url()}}catch(e){return {url:p.url()||u,error:String(e).slice(0,600)}}}
async function details(p,url,card){const nav=await go(p,url);let s=await state(p);if(s.blocked||s.consent)return {...card,detail_status:'access_blocked',detail_error:s.consent?'CONSENT_REQUIRED':'VERIFICATION_REQUIRED',detail_navigation:nav};
 if(nav.error)return {...card,detail_status:'network_error',detail_error:nav.error,detail_navigation:nav};
 try{await p.locator('h1').first().waitFor({timeout:Math.min(6000,timeout())})}catch{}
 try{await p.locator('[data-item-id="address"],[data-item-id^="phone"],a[data-item-id="authority"]').first().waitFor({timeout:Math.min(5000,timeout())})}catch{}
 s=await state(p);if(s.blocked||s.consent)return {...card,detail_status:'access_blocked',detail_error:'VERIFICATION_OR_CONSENT_REQUIRED',detail_navigation:nav};
 const d=await p.evaluate(()=>{const pick=sel=>{const el=document.querySelector(sel);return el?{text:el.innerText||'',label:el.getAttribute('aria-label')||'',href:el.getAttribute('href')||'',item_id:el.getAttribute('data-item-id')||''}:null};return {title:document.querySelector('h1')?.innerText||'',address:pick('[data-item-id="address"]'),phone:pick('[data-item-id^="phone"]'),authority:pick('a[data-item-id="authority"]'),category:document.querySelector('button[jsaction*="category"]')?.innerText||'',canonical:document.querySelector('link[rel="canonical"]')?.href||'',visible_url:location.href,permanently_closed:/Permanently closed|永久关闭/i.test(document.body.innerText)}});
 const actual=mapsURL(d.visible_url)?d.visible_url:(mapsURL(d.canonical)?d.canonical:url);
 if(!d.title||(!d.address&&!d.phone&&!d.authority))return {...card,detail:d,detail_status:nav.error?'network_error':'parse_incomplete',detail_error:nav.error||'DETAIL_IDENTITY_FIELDS_MISSING',detail_navigation:nav};
 return {...card,business_name:d.title,maps_url:actual,source_url_kind:mapsURL(actual)?'place_url':card.source_url_kind,source_url_verified:!!nav.http_status&&nav.http_status<400,detail_status:'ok',detail_navigation:nav,detail:d};}
async function main(){try{
 try{browser=await chromium.launch({headless:input.headless,...(input.executable?{executablePath:input.executable}:{}),timeout:20000});}
 catch(e){console.log(JSON.stringify({status:'dependency_unavailable',error:'dependency_unavailable: '+String(e).slice(0,700),results:[],request_count:0,terminal_evidence:'unconfirmed'}));return;}
 const context=await browser.newContext({locale:'en-US',viewport:{width:1280,height:900},acceptDownloads:false});
 await context.route('**/*',route=>{const r=route.request();let x;try{x=new URL(r.url())}catch{return route.abort()};const h=x.hostname;const allowed=['google.com','gstatic.com','googleapis.com','googleusercontent.com'].some(d=>h===d||h.endsWith('.'+d));
 if(x.protocol!=='https:'||!allowed||x.username||x.password||['image','media','font'].includes(r.resourceType()))return route.abort();return route.continue();});
 const page=await context.newPage();const nav=await go(page,input.search_url);let s=await state(page);
 if(s.blocked||s.consent){console.log(JSON.stringify({status:'access_blocked',error:s.consent?'CONSENT_REQUIRED':'VERIFICATION_REQUIRED',navigation:nav,request_count:requests,results:[],terminal_evidence:'unconfirmed'}));return}
 try{await page.locator('[role="article"] a.hfpxzc, [role="article"] a[href*="/maps/place/"], h1').first().waitFor({timeout:Math.min(12000,timeout())})}catch{}
 s=await state(page);if(s.blocked||s.consent){console.log(JSON.stringify({status:'access_blocked',error:'VERIFICATION_OR_CONSENT_REQUIRED',navigation:nav,request_count:requests,results:[],terminal_evidence:'unconfirmed'}));return}
 const cards=new Map();let terminal='unconfirmed',scrolls=0,stalls=0;
 while(Date.now()<deadline&&cards.size<input.max_results&&scrolls<=input.max_scrolls){
 const rows=await page.locator('[role="article"]').evaluateAll(nodes=>nodes.map(n=>{const a=n.querySelector('a.hfpxzc')||n.querySelector('a[href*="/maps/place/"]');return a?{business_name:a.getAttribute('aria-label')||a.innerText||'',maps_url:a.href,card_text:(n.innerText||'').slice(0,1200)}:null}).filter(Boolean));
 let added=0;for(const r of rows){if(mapsURL(r.maps_url)&&r.business_name&&!cards.has(r.maps_url)){cards.set(r.maps_url,r);added++;if(cards.size>=input.max_results)break}}
 s=await state(page);if(s.blocked||s.consent){errors.push('VERIFICATION_REQUIRED_DURING_LIST');break}
 if(/you.ve reached the end of the list|您已浏览完此列表|已显示所有结果/i.test(s.text))terminal=cards.size>=input.max_results?'unconfirmed':'end_of_list';
 if(!cards.size&&/No results found|couldn.t find|找不到结果|没有找到结果/i.test(s.text)){terminal='no_results';break}
 if(!cards.size&&await page.locator('h1').count()){
 const panel=await page.evaluate(()=>({title:document.querySelector('h1')?.innerText?.trim()||'',address:document.querySelector('[data-item-id="address"]')?.innerText?.trim()||'',phone:document.querySelector('[data-item-id^="phone"]')?.innerText?.trim()||'',authority:document.querySelector('a[data-item-id="authority"]')?.href||'',visible_url:location.href,canonical:document.querySelector('link[rel="canonical"]')?.href||'',og_url:document.querySelector('meta[property="og:url"]')?.content||''}));
 const source=singlePlaceSource(panel);if(source){cards.set(source.url,{business_name:panel.title,maps_url:source.url,card_text:panel.title,source_url_kind:source.kind});terminal='single_place';break}}
 if(terminal==='end_of_list'||cards.size>=input.max_results)break;
 if(!added)stalls++;else stalls=0;if(stalls>=3){errors.push('LIST_SCROLL_STALLED');break}
 const feed=page.locator('[role="feed"]').first();if(!await feed.count()){errors.push(nav.error||'RESULT_LIST_NOT_RENDERED');break}
 await feed.evaluate(el=>el.scrollTop=el.scrollHeight);scrolls++;await page.waitForTimeout(900);
 }
 const results=[];const detail=await context.newPage();
 for(const card of cards.values()){
 if(Date.now()>=deadline){errors.push('TIME_BUDGET_REACHED');break}
 const r=await details(detail,card.maps_url,card);results.push(r);console.log(JSON.stringify({checkpoint_result:r}));
 if(r.detail_status==='access_blocked'){errors.push(r.detail_error);break}
 }
 if(results.length<cards.size&&!errors.includes('TIME_BUDGET_REACHED'))errors.push('DETAILS_NOT_ALL_READ');
 const status=errors.some(e=>/VERIFICATION|CONSENT/.test(e))?'access_blocked':((!results.length&&nav.error)||results.some(r=>r.detail_status==='network_error')||errors.some(e=>/TimeoutError|net::/.test(e))?'network_error':(errors.length||results.some(r=>r.detail_status!=='ok')||!['end_of_list','no_results'].includes(terminal)?'partial':'ok'));
 console.log(JSON.stringify({status,error:errors.join('; '),navigation:nav,results,request_count:requests,terminal_evidence:terminal,scrolls,list_candidates:cards.size,budget_ms:input.budget_ms,coverage:'bounded_public_maps_query_not_city_census'}));
 }catch(e){console.log(JSON.stringify({status:'network_error',error:String(e).slice(0,800),results:[],request_count:requests,terminal_evidence:'unconfirmed'}))}finally{if(browser)await browser.close()}}
main();
'''

def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

def clean(value):
    chars=''.join(' ' if ord(c)<32 or unicodedata.category(c)=='Co' else c for c in str(value or ''))
    return ' '.join(chars.split())

def canonical_place_url(value, *, allow_single_search_panel=False):
    try:
        u=urlsplit(value)
        is_place=u.path.startswith('/maps/place/')
        is_panel=allow_single_search_panel and u.path.startswith('/maps/search/') and len(u.path)>len('/maps/search/')
        if u.scheme!='https' or u.hostname not in {'google.com','www.google.com','maps.google.com'} or not (is_place or is_panel) or u.username or u.password:
            return ''
        return urlunsplit(('https','www.google.com',u.path,u.query if is_panel else '',''))
    except ValueError:
        return ''

def place_identity(url, *, single_panel_identity=None):
    url=canonical_place_url(url,allow_single_search_panel=bool(single_panel_identity))
    if not url:
        return ''
    if single_panel_identity:
        identity=json.dumps([url,*single_panel_identity],ensure_ascii=False,separators=(',',':'))
        return 'google_maps_observation_sha256:'+hashlib.sha256(identity.encode()).hexdigest()
    # A real Maps data identifier is more stable than display names or map zoom.
    match=re.search(r'!1s([^!/?]+)',url)
    return ('google_maps_data:'+match.group(1)) if match else ('google_maps_url_sha256:'+hashlib.sha256(url.encode()).hexdigest())

def website_from_authority(value):
    try:
        u=urlsplit(value)
        if u.hostname in {'www.google.com','google.com'} and u.path=='/url':
            value=(parse_qs(u.query).get('q') or parse_qs(u.query).get('url') or [''])[0];u=urlsplit(value)
        host=(u.hostname or '').lower()
        if u.scheme not in {'https','http'} or not host or u.username or u.password or (u.port and u.port not in {80,443}):
            return '', 'invalid'
        if host=='localhost' or host.endswith(('.local','.internal')) or '.' not in host:
            return '', 'non_public'
        try:
            if not ipaddress.ip_address(host).is_global:return '', 'non_public'
        except ValueError:
            pass
        if host=='sites.google.com' or host.endswith('.business.site'):
            return value,'hosted_business_site'
        if re.search(r'(^|\.)google\.',host) or host in {'goo.gl','g.page'}:
            return '', 'google_internal'
        if any(host==x or host.endswith('.'+x) for x in ('facebook.com','instagram.com','linkedin.com','yelp.com','tripadvisor.com')):
            return '', 'social_or_directory'
        return value,'maps_authority_business_candidate'
    except ValueError:
        return '', 'invalid'

def normalize_result(raw, query, city, state):
    """Convert a genuine observed Maps panel without inferring target city/phone."""
    d=raw.get('detail') or {}
    name=clean(raw.get('business_name',''))
    is_panel=bool(raw.get('source_url_kind')=='single_place_search_panel' and raw.get('source_url_verified') is True and
        raw.get('detail_status')=='ok' and d.get('title') and d.get('address') and (d.get('phone') or d.get('authority')))
    url=canonical_place_url(raw.get('maps_url',''),allow_single_search_panel=is_panel)
    panel_address=clean((d.get('address') or {}).get('label') or (d.get('address') or {}).get('text'))
    identity=place_identity(url,single_panel_identity=[name.casefold(),panel_address.casefold()] if is_panel else None)
    if not identity or not name:
        return None
    def field(key,label):
        value=d.get(key) or {}
        text=value.get('label') or value.get('text') or ''
        return clean(re.sub(r'^'+label+r'\s*:\s*','',text,flags=re.I))
    address=field('address','Address')
    phone=field('phone','Phone')
    authority=(d.get('authority') or {}).get('href','')
    website,kind=website_from_authority(authority)
    match=re.search(r',\s*([^,]+),\s*(WA|Washington)\s+(\d{5}(?:-\d{4})?)\b',address,re.I)
    observed_city=clean(match.group(1)) if match else ''
    observed_state='WA' if match else ''
    city_match='matched' if observed_city.casefold()==city.casefold() and observed_state==state.upper() else ('different_city' if observed_city else 'unconfirmed')
    stamp=utc_now()
    evidence=[]
    for key,value,selector in [('business_name',name,'h1'),('formatted_address',address,'[data-item-id="address"]'),('phone',phone,'[data-item-id^="phone"]'),('website',website,'a[data-item-id="authority"]')]:
        if value:
            evidence.append({'field':key,'value':value,'url':url,'selector':selector if d else 'a.hfpxzc[aria-label]','observed_at':stamp,'method':'google_maps_public_place_panel' if d else 'google_maps_public_result_card'})
    return PlaceSearchResult(provider='browser_maps',provider_result_id=identity,place_id='',
        business_name=name,formatted_address=address,city=observed_city,state=observed_state,country='US' if match else '',
        postal_code=match.group(3) if match else '',phone=phone,website=website,
        business_status='CLOSED_PERMANENTLY' if d.get('permanently_closed') else '',
        primary_type=clean(d.get('category','')),types=[re.sub(r'\s+','_',clean(d['category']).lower())] if d.get('category') else [],
        source_query=query,source_url=url,fetched_at=stamp,raw_payload={
            'source_kind':'google_maps_public','maps_url':url,'source_url_kind':'single_place_search_panel' if is_panel else 'place_url',
            'source_url_verified':raw.get('source_url_verified') is True,
            'identity_method':'observed_url_name_address_fingerprint_not_google_places_id' if is_panel else 'observed_maps_data_id_or_url_fingerprint_not_google_places_id',
            'city_match':city_match,'requested_city':city,'requested_state':state,
            'city_evidence':address,'detail_status':raw.get('detail_status','unconfirmed'),
            'detail_error':raw.get('detail_error',''),'authority_url':authority,'website_kind':kind,
            'field_evidence':evidence,'card_excerpt':clean(raw.get('card_text',''))[:500],
            'coverage':'bounded_public_maps_query_not_city_census'})


class MapsDiscovery:
    provider_name='browser_maps'

    def __init__(self, cache_dir=None, *, max_results=20, max_scrolls=10, budget_seconds=150, headless=True):
        self.cache_dir=Path(cache_dir or ROOT/'preview-data/maps-discovery').resolve()
        self.cache_dir.mkdir(parents=True,exist_ok=True)
        self.max_results=max(1,min(60,int(max_results)))
        self.max_scrolls=max(0,min(20,int(max_scrolls)))
        self.budget_seconds=max(15,min(240,int(budget_seconds)))
        self.headless=bool(headless)

    @property
    def configured(self):
        return not resolve_browser_runtime(ROOT)['error']

    def _module(self):
        return resolve_browser_runtime(ROOT)['module']

    def _scrape(self, query, limit):
        from urllib.parse import quote
        search_url='https://www.google.com/maps/search/'+quote(query,safe='')+'?hl=en'
        runtime=resolve_browser_runtime(ROOT)
        payload={'search_url':search_url,'max_results':limit,'max_scrolls':self.max_scrolls,'navigation_ms':22000,'budget_ms':self.budget_seconds*1000,'executable':runtime['executable'],'headless':self.headless}
        execution=run_browser_script(_MAPS_BROWSER,payload,runtime,self.budget_seconds+25)
        out,err=execution['stdout'],execution['stderr']
        if execution['status']=='dependency_unavailable':
            return {'status':'dependency_unavailable','error':execution['error'],'results':[],'request_count':0,'terminal_evidence':'unconfirmed'}
        try:
            if not execution['timed_out']:
                result=json.loads(out.strip().splitlines()[-1])
                result['browser_stopped']=execution.get('returncode')==0
                return result
        except (ValueError,IndexError):
            return {'status':'network_error','error':('PUBLIC_MAPS_BROWSER_FAILURE: '+(err or out)[-500:]),'results':[],'request_count':1,'terminal_evidence':'unconfirmed'}
        retained=[]
        for line in out.splitlines():
            try:
                checkpoint=json.loads(line)
                if checkpoint.get('checkpoint_result'):retained.append(checkpoint['checkpoint_result'])
            except ValueError:pass
        return {'status':'network_error','error':'PUBLIC_MAPS_PROCESS_TIME_BUDGET_REACHED','results':retained,'request_count':1,'terminal_evidence':'unconfirmed'}

    def _run(self,query,city,state,limit):
        if not isinstance(query,str) or not query.strip() or len(query)>300 or not isinstance(city,str) or not city.strip() or state.upper()!='WA':
            raise ValueError('请输入华盛顿州城市和有效公开检索词')
        raw=self._scrape(query.strip(),limit)
        results=[];seen=set();rejected=[]
        for item in raw.get('results',[]):
            result=normalize_result(item,query,city.strip(),state.upper())
            if result and result.provider_result_id not in seen:
                seen.add(result.provider_result_id);results.append(asdict(result))
            elif not result:
                rejected.append({'reason':'MAPS_PLACE_URL_OR_NAME_MISSING','raw_record':item})
        run={k:v for k,v in raw.items() if k!='results'}
        run['raw_observations']=raw.get('results',[])
        detail_errors=[r.get('detail_error') or 'RESULT_DETAIL_PARSE_INCOMPLETE' for r in raw.get('results',[]) if r.get('detail_status')!='ok']
        if detail_errors:
            run['error']='; '.join(dict.fromkeys(filter(None,[run.get('error',''),*detail_errors])))
            if run.get('status')=='ok':run['status']='partial'
        if rejected:
            run['rejected_records']=rejected
            run['error']='; '.join(filter(None,[run.get('error',''),'MAPS_PLACE_URL_OR_NAME_MISSING']))
            if run.get('status')=='ok':run['status']='partial'
        run.update(provider=self.provider_name,source_kind='google_maps_public',query=query,city=city.strip(),state=state.upper(),results=results,
            snapshot_id=str(uuid.uuid4()),collected_at=utc_now(),max_results=limit,max_scrolls=self.max_scrolls,coverage='bounded_public_maps_query_not_city_census')
        error=run.get('error','')
        if run['status'] in {'network_error','dependency_unavailable'}:run['stop_reason']=run['status']
        elif run['status']=='access_blocked':run['stop_reason']='access_blocked'
        elif detail_errors:run['stop_reason']='detail_parse_incomplete'
        elif 'TIME_BUDGET_REACHED' in error:run['stop_reason']='time_budget_limit'
        elif 'LIST_SCROLL_STALLED' in error:run['stop_reason']='list_scroll_stalled'
        elif run.get('terminal_evidence')=='single_place' and len(results)==1 and len(raw.get('results',[]))==1 and raw['results'][0].get('detail_status')=='ok':run['stop_reason']='single_place_coverage_unknown'
        elif len(results)>=limit:run['stop_reason']='result_limit'
        elif run.get('terminal_evidence') in {'end_of_list','no_results'}:run['stop_reason']=run['terminal_evidence']
        elif run.get('scrolls',0)>=self.max_scrolls:run['stop_reason']='scroll_limit'
        else:run['stop_reason']='unconfirmed'
        path=self.cache_dir/(run['snapshot_id']+'.json')
        temporary=path.with_suffix('.tmp');temporary.write_text(json.dumps(run,ensure_ascii=False,indent=2));temporary.replace(path)
        return run

    def search_places(self,query,city,state,page_cursor='',page_size=20):
        size=max(1,min(60,int(page_size)))
        if page_cursor:
            try:
                token=json.loads(page_cursor);snapshot=str(uuid.UUID(token['snapshot_id']));offset=int(token['offset'])
                run=json.loads((self.cache_dir/(snapshot+'.json')).read_text())
                if offset<0 or (run['query'],run['city'],run['state'])!=(query,city.strip(),state.upper()):
                    raise ValueError('cursor query mismatch')
            except (ValueError,KeyError,OSError,TypeError,json.JSONDecodeError) as exc:
                return ProviderPage(self.provider_name,query,city,state,page_cursor,status='invalid_cursor',error=str(exc))
        else:
            run=self._run(query,city,state,self.max_results);offset=0
        values=run['results'][offset:offset+size]
        next_offset=offset+len(values)
        cursor=json.dumps({'snapshot_id':run['snapshot_id'],'offset':next_offset},separators=(',',':')) if next_offset<len(run['results']) else ''
        page=ProviderPage(self.provider_name,query,city,state,page_cursor,
            results=[PlaceSearchResult(**r) for r in values],next_page_cursor=cursor,status=run['status'],error=run.get('error',''),
            request_count=run.get('request_count',0) if not page_cursor else 0,fetched_at=run['collected_at'])
        page.coverage=run['coverage'];page.terminal_evidence=run.get('terminal_evidence','unconfirmed');page.snapshot_id=run['snapshot_id']
        return page

    def collect_city(self,city,state='WA',families=FAMILIES,max_results_per_query=5,observe=None):
        families=list(families)
        if not families or len(families)>10 or any(not isinstance(x,str) or not x.strip() or len(x)>100 for x in families):
            raise ValueError('请输入1–10个有效检索词')
        runs=[];queries=[];unique={}
        def emit(event):
            if observe is not None:observe(event)
        for index,family in enumerate(families):
            emit({'phase':'maps_query_started','query_family':family,'query_index':index+1,'total_queries':len(families),'saved_results':len(unique),'city':city,'state':state})
            run=self._run(f'{family} {city} {state}',city,state,max(1,min(60,int(max_results_per_query))))
            run['query_family']=family
            runs.append(run)
            for r in run['results']:
                key=r['provider_result_id']
                if key not in unique:unique[key]=r
                elif r['raw_payload']['detail_status']=='ok' and unique[key]['raw_payload']['detail_status']!='ok':unique[key]=r
            summary={'query':run['query'],'query_family':family,'status':run['status'],'error':run.get('error',''),'results_count':len(run['results']),
                'stop_reason':run['stop_reason'],'terminal_evidence':run.get('terminal_evidence','unconfirmed'),'snapshot_id':run['snapshot_id']}
            queries.append(summary)
            emit({'phase':'maps_query_finished','query_family':family,'query_index':index+1,'total_queries':len(families),'saved_results':len(unique),'city':city,'state':state,**summary})
            if run['status'] in {'access_blocked','network_error','dependency_unavailable'}:break
        errors=[{'query_family':q['query_family'],'status':q['status'],'error':q['error']} for q in queries if q['error'] or q['status'] not in {'ok','partial'}]
        status='dependency_unavailable' if any(r['status']=='dependency_unavailable' for r in runs) else ('access_blocked' if any(r['status']=='access_blocked' for r in runs) else ('network_error' if any(r['status']=='network_error' for r in runs) else ('ok' if all(r['status']=='ok' for r in runs) else 'partial')))
        output={'provider':self.provider_name,'city':city,'state':state,'collected_at':utc_now(),'query_runs':runs,'results':list(unique.values()),
            'queries':queries,'errors':errors,'coverage':f"本轮公开地图检索：{city}, {state}；检索类别：{'、'.join(families)}；每类最多 {max(1,min(60,int(max_results_per_query)))} 家；已执行 {len(runs)}/{len(families)} 类。结果为地图排序下的有界样本，不代表全城商家已穷尽。" + (' 单店详情页已读取；该类别搜索覆盖范围未确认。' if any(q.get('stop_reason')=='single_place_coverage_unknown' for q in queries) else ''),'status':status,
            'requested_families':families,'executed_family_count':len(runs)}
        path=self.cache_dir/('city-'+str(uuid.uuid4())+'.json');path.write_text(json.dumps(output,ensure_ascii=False,indent=2));output['evidence_file']=str(path)
        return output


BrowserMapsProvider=MapsDiscovery

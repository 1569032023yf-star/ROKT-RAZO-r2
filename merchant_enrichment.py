"""Bounded public website discovery; all results live outside the business database.

No credentials, cookies, outbound messages or production writes are used. A verified
website identifies a public contact source, not sales eligibility or operating status.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import json
import re
import sqlite3
import time
import uuid
from browser_runtime import resolve_browser_runtime, run_browser_script
from merchant_workspace import archive_id

ROOT = Path(__file__).resolve().parent
DEFAULT_DB = ROOT / "preview-data" / "merchant-enrichment.sqlite3"
RETRYABLE = {"network_error", "dependency_unavailable"}
FINISHED = {"complete", "no_public_email", "identity_review", "not_found"}

# Clean ephemeral browser context; never attach to a user browser/profile. Only public
# Public rendering resources are allowed in this fresh context. Private/reserved
# destinations, downloads, media and non-read requests remain blocked.
_BROWSER = r'''
const fs=require('fs'), dns=require('dns').promises, net=require('net');
const {chromium}=require(process.env.ROKT_PLAYWRIGHT_MODULE);
const input=JSON.parse(globalThis.__ROKT_INPUT__ || fs.readFileSync(0,'utf8'));
const blocked=['facebook.com','instagram.com','linkedin.com','yelp.com','yellowpages.com','mapquest.com','tripadvisor.com','youtube.com','bing.com','google.com','reddit.com'];
const hostname=u=>new URL(u).hostname.toLowerCase().replace(/^www\./,'');
const external=u=>{try{const h=hostname(u);return !blocked.some(x=>h===x||h.endsWith('.'+x));}catch{return false}};
const safetyErrors=new Map();
const safe=async u=>{try{const x=new URL(u);if(!['http:','https:'].includes(x.protocol)||x.username||x.password||(x.port&&!['80','443'].includes(x.port)))return false;
 const rows=await dns.lookup(x.hostname,{all:true});return rows.length>0&&rows.every(r=>{const a=r.address.toLowerCase();if(net.isIP(a)===4){const p=a.split('.').map(Number);return !(p[0]===0||p[0]===10||p[0]===127||p[0]>=224||(p[0]===169&&p[1]===254)||(p[0]===172&&p[1]>=16&&p[1]<=31)||(p[0]===192&&p[1]===168)||(p[0]===100&&p[1]>=64&&p[1]<=127)||(p[0]===198&&p[1]>=18&&p[1]<=19));}return !(/^(::|fc|fd|fe[89ab]|ff)/i.test(a));});}catch(e){safetyErrors.set(u,'public_dns_lookup_failed: '+(e.code||String(e)));return false}};
function decoded(u){try{const x=new URL(u);if(x.hostname.endsWith('bing.com')&&x.pathname==='/ck/a'){const v=x.searchParams.get('u')||'';if(v.startsWith('a1'))return Buffer.from(v.slice(2),'base64').toString();}if(x.hostname.endsWith('google.com')&&x.pathname==='/url')return x.searchParams.get('q')||x.searchParams.get('url')||u;return u;}catch{return u}}
// BEGIN_PUBLIC_CANDIDATE_HELPERS — pure functions, also exercised offline.
function businessSearchName(value){return String(value||'').replace(/["“”]/g,' ').replace(/(?:[,\s]+(?:L\.?L\.?C\.?|INC\.?|INCORPORATED|CORP\.?|CORPORATION|LTD\.?|LIMITED))+\s*$/ig,'').replace(/\s+/g,' ').trim()}
function businessSearchQuery(subject){const name=businessSearchName(subject.business_name);return ['"'+name+'"',subject.city,subject.state,subject._public_only?subject.formatted_address:'','official website'].filter(Boolean).join(' ')}
function candidateTokens(value){const ignored=new Set(['the','and','of','at','for','llc','inc','incorporated','corp','corporation','ltd','limited','company','official','website']);return [...new Set(String(value||'').normalize('NFKD').replace(/[\u0300-\u036f]/g,'').toLowerCase().match(/[a-z0-9]+/g)||[])].filter(x=>x.length>2&&!ignored.has(x))}
function candidateRejectReason(url){try{const u=new URL(url),h=hostname(url);if(!['https:','http:'].includes(u.protocol)||u.username||u.password||(u.port&&!['80','443'].includes(u.port)))return 'invalid_public_url';if(!external(url))return 'social_or_search_directory';
 const directories=['wikipedia.org','wikidata.org','britannica.com','amazon.com','amazon.co.uk','ebay.com','etsy.com','aliexpress.com','alibaba.com','temu.com','wish.com','bbb.org','chamberofcommerce.com','opencorporates.com','dnb.com','manta.com','zoominfo.com','rocketreach.co','signalhire.com','indeed.com','glassdoor.com'];
 if(directories.some(d=>h===d||h.endsWith('.'+d)))return 'encyclopedia_marketplace_or_directory';
 let location=(h+u.pathname+' '+u.search).toLowerCase();try{location=decodeURIComponent(location)}catch{}
 if(/(?:^|[./_?&=\s-])(?:login|log-in|signin|sign-in|oauth\d*|auth|authenticate|authentication|authorize|authorization|accounts?|sso|cart|checkout)(?:[./_?&=\s-]|$)/i.test(location))return 'authentication_or_transaction_page';
 if(/\/(?:business-directory|business-listing|business-listings|directory|listing|listings)(?:\/|$)/i.test(u.pathname))return 'directory_listing_page';
 return ''}catch{return 'invalid_public_url'}}
function rankBusinessCandidates(subject,rows,limit=3){const tokens=candidateTokens(businessSearchName(subject.business_name)),ranked=[],rejected=[];const cityTokens=candidateTokens(subject.city);
 for(const [index,rowValue] of rows.entries()){const row=typeof rowValue==='string'?{url:rowValue}:rowValue;const url=decoded(row.url||''),reason=candidateRejectReason(url);if(reason){rejected.push({url,title:row.title||'',reason});continue}
 const title=String(row.title||''),snippet=String(row.snippet||''),titleSet=new Set(candidateTokens(title)),snippetSet=new Set(candidateTokens(snippet));const host=hostname(url),domain=host.replace(/[^a-z0-9]/g,'');
 const titleMatches=tokens.filter(t=>titleSet.has(t)),snippetMatches=tokens.filter(t=>snippetSet.has(t)),domainMatches=tokens.filter(t=>domain.includes(t));const matched=new Set([...titleMatches,...snippetMatches,...domainMatches]);const count=Math.max(tokens.length,1),coverage=matched.size/count,titleCoverage=titleMatches.length/count,domainCoverage=domainMatches.length/count;
 if(!tokens.length||matched.size<Math.min(2,tokens.length)||coverage<0.6||(titleCoverage<0.4&&domainCoverage<0.4)){rejected.push({url,title,reason:'insufficient_business_name_match',name_coverage:coverage});continue}
 const cityMatch=cityTokens.length>0&&cityTokens.every(t=>titleSet.has(t)||snippetSet.has(t));let pathBonus=0;try{const p=new URL(url).pathname;pathBonus=p==='/'?3:0;if(/contact|location|store|visit|about/i.test(p))pathBonus+=2}catch{}
 const score=Math.round(60*titleCoverage+40*domainCoverage+25*(snippetMatches.length/count)+(cityMatch?8:0)+pathBonus);
 ranked.push({url,title,snippet:snippet.slice(0,700),score,name_coverage:coverage,title_coverage:titleCoverage,domain_coverage:domainCoverage,city_in_search_result:cityMatch,search_position:index});
 }
 ranked.sort((a,b)=>b.score-a.score||a.search_position-b.search_position);const byHost=new Set(),candidates=[];
 for(const row of ranked){const host=hostname(row.url);if(byHost.has(host)){rejected.push({url:row.url,title:row.title,reason:'same_domain_lower_ranked'});continue}byHost.add(host);candidates.push(row);if(candidates.length>=limit)break}
 return {candidates,ranked,rejected};}
function isRecoverableBody(text,title=''){const value=String(text||'').trim(),head=(title+' '+value.slice(0,1800));if(/captcha|verify (you are|that you)|unusual traffic|access denied|just a moment|checking your browser|before you continue to google|异常流量|人机验证|安全验证|ERR_[A-Z_]+|DNS_PROBE_FINISHED|site can.t be reached|无法访问此网站|无法显示此网页/i.test(head))return false;return value.length>=160&&((value.match(/[a-zA-Z0-9]+/g)||[]).length>=20||(value.match(/[\u3400-\u9fff]/g)||[]).length>=70)}
// END_PUBLIC_CANDIDATE_HELPERS
async function main(){let browser;try{
 try{browser=await chromium.launch({headless:true,...(input.executable?{executablePath:input.executable}:{}),timeout:20000});}
 catch(e){console.log(JSON.stringify({status:'dependency_unavailable',error:'dependency_unavailable: '+String(e).slice(0,700)}));return;}
 const context=await browser.newContext({acceptDownloads:false});
 await context.route('**/*',async route=>{const r=route.request();if(!['GET','HEAD'].includes(r.method())||!['document','script','stylesheet','xhr','fetch'].includes(r.resourceType()))return route.abort();if(!await safe(r.url()))return route.abort();return route.continue();});
 const capture=async (url,captureType='website')=>{const finish=value=>{const result={...value,requested_url:url,capture_type:captureType};if(captureType!=='search')console.log(JSON.stringify({checkpoint_page:result}));return result};if(!await safe(url))return finish({url,error:safetyErrors.get(url)||'non_public_url_rejected'});const p=await context.newPage();let response,navigationWarning='';try{
 try{response=await p.goto(url,{waitUntil:'domcontentloaded',timeout:input.timeout_ms})}catch(e){navigationWarning=String(e).slice(0,700)}
 await p.locator('body').waitFor({timeout:3000});
 const text=(await p.locator('body').innerText()).slice(0,80000),title=await p.title();const access=/captcha|verify (you are|that you)|unusual traffic|access denied|just a moment|checking your browser|before you continue to google|异常流量|验证您|人机验证|安全验证/i.test(title+' '+text.slice(0,1800))||/\/sorry\//.test(p.url());
 if(navigationWarning&&!access&&!isRecoverableBody(text,title))return finish({url:p.url()||url,title,text,error:navigationWarning,status:0,http_status_confirmed:false,navigation_warning:navigationWarning});
 const searchResults=captureType==='search'?await p.locator('#search a:has(h3), #b_results li.b_algo h2 a').evaluateAll(xs=>xs.slice(0,15).map(a=>{const heading=a.querySelector('h3,h2')||a.closest('h2');const container=a.closest('li.b_algo')||a.closest('.MjjYud')||a.closest('.g')||a.parentElement?.parentElement?.parentElement;const summary=container?.querySelector('.b_caption p,.VwiC3b,.IsZvec,[data-sncf]');return {url:a.href,title:(heading?.innerText||a.innerText||'').trim().slice(0,300),snippet:(summary?.innerText||container?.innerText||'').trim().slice(0,1000)}})):[];
 const contactFormPresent=!!input.subject?._public_only&&captureType!=='search'&&await p.locator('form:visible').evaluateAll(forms=>forms.some(f=>f.querySelector('input[type="email"]')&&f.querySelector('textarea')));
 return finish({url:p.url(),title,text,status:response?.status()||0,http_status_confirmed:!!response,...(navigationWarning?{navigation_warning:navigationWarning}:{}),blocked:access,contact_form_present:contactFormPresent,links:await p.locator('a[href]').evaluateAll(xs=>xs.slice(0,1000).map(a=>({url:a.href,text:(a.innerText||'').slice(0,100)}))),email_links:await p.locator('a[href^="mailto:"]').evaluateAll(xs=>xs.filter(a=>a.getClientRects().length&&getComputedStyle(a).visibility!=='hidden').map(a=>({href:a.getAttribute('href'),text:(a.innerText||a.getAttribute('aria-label')||'').slice(0,160),visible:true}))),search_links:searchResults.map(row=>row.url),search_results:searchResults});
 }catch(e){let text='';try{text=(await p.locator('body').innerText({timeout:1000})).slice(0,3000)}catch{};const blocked=/异常流量|unusual traffic|captcha|verify you|access denied|人机验证/i.test(text);return finish({url:p.url()||url,error:blocked?'':String(e).slice(0,700),blocked,text,status:0,http_status_confirmed:false,...(navigationWarning?{navigation_warning:navigationWarning}:{})});}finally{await p.close().catch(()=>{})}};
 let candidates=input.hints||[], search=null, searches=[];
 if(!candidates.length){const q=businessSearchQuery(input.subject);
 for(const [provider,base] of [['google','https://www.google.com/search?q='],['bing','https://www.bing.com/search?q=']]){
 const attempt=await capture(base+encodeURIComponent(q),'search');attempt.provider=provider;attempt.query=q;searches.push(attempt);
 if(attempt.error||attempt.blocked||attempt.status>=400)continue;
 search=attempt;const ranking=rankBusinessCandidates(input.subject,attempt.search_results||attempt.search_links||[],3);attempt.candidate_ranking=ranking;attempt.qualified_candidate_count=ranking.candidates.length;candidates=ranking.candidates.map(row=>row.url);
 if(candidates.length)break;
 }
 if(!search){search=searches.find(x=>x.blocked)||searches[searches.length-1];console.log(JSON.stringify({search,searches,pages:[]}));return;}
 }
 const pages=[];
 for(const candidate of candidates.slice(0,3)){const p=await capture(candidate);pages.push(p);if(p.error||p.blocked)continue;
 const host=hostname(p.url);const contactRank=u=>/contact/i.test(u)?0:/customer.?service|support/i.test(u)?1:/faq|frequently.asked/i.test(u)?2:/location|visit|stores/i.test(u)?3:4;const contacts=[...new Set(p.links.filter(a=>/contact|about|locations|visit|our stores|faq|frequently.asked|customer.?service|support/i.test(a.text+' '+a.url)).map(a=>a.url).filter(u=>{try{return hostname(u)===host&&!/privacy|terms|policy|cart|checkout|login|signin|oauth|account/i.test(u)}catch{return false}}))].sort((a,b)=>contactRank(a)-contactRank(b)).slice(0,4);
 for(const u of contacts)if(!pages.some(x=>x.url===u)){if(input.subject?._public_only)await new Promise(r=>setTimeout(r,1000));pages.push(await capture(u));}
 }
 console.log(JSON.stringify({search,searches,pages,candidates}));
 }catch(e){console.log(JSON.stringify({error:String(e).slice(0,700)}));}finally{if(browser)await browser.close()}}
main();
'''

def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

def _tokens(value):
    ignored = {"the", "and", "llc", "inc", "co", "company", "store", "shop"}
    return {t for t in re.findall(r"[a-z0-9]+", (value or "").lower()) if t not in ignored and len(t)>2}

def _evidence(field, value, page, reason):
    text = page.get("text", "")
    at = text.lower().find(value.lower())
    excerpt = text[max(0, at-50):at+len(value)+70] if at >= 0 else text[:160]
    return {"field":field,"value":value,"url":page["url"],"excerpt":excerpt,
            "reason":reason,"observed_at":_now(),"content_sha256":hashlib.sha256(text.encode()).hexdigest()}

def assess(subject, observation):
    """Pure field verification. Search snippets alone never verify contact fields."""
    search = observation.get("search") or {}
    base = {"website":"","email":"","email_scope":"","confidence":"unverified","evidence":[],"method":"hint_verification" if observation.get("hinted") else "public_search"}
    base['read_warnings']=list(observation.get('read_warnings',[]))
    if observation.get('map_lookup'):
        base['map_lookup']=observation['map_lookup']
    if observation.get('discovery_method')=='maps_website_discovery':
        base['method']='maps_website_discovery'
        base['map_lookup']=observation.get('map_lookup',{})
        base['evidence'].extend(observation.get('map_evidence',[]))
    base['search_sources']=[{k:s.get(k) for k in ('provider','url','status','blocked','error')} | {'candidate_count':len(s.get('search_links',[]))} for s in observation.get('searches',[])]
    if observation.get('status')=='dependency_unavailable':
        return dict(base,state='dependency_unavailable',error=observation.get('error','dependency_unavailable'))
    if observation.get("error") or search.get("error"):
        return dict(base,state="network_error",error=observation.get("error") or search["error"])
    if search.get("blocked") or search.get("status",0)>=400:
        return dict(base,state="access_blocked",error="公开检索被验证或访问限制拦截")
    pages = observation.get("pages",[])
    names = _tokens(subject.get("business_name"))
    verified = []
    for page in pages:
        if page.get("error") or page.get("blocked") or page.get("status",0)>=400:
            continue
        text = page.get("text","")
        overlap = len(names & _tokens(text+" "+page.get("title","")))/max(1,len(names))
        city = subject.get("city","").strip()
        location = bool(city and re.search(r"\b"+re.escape(city)+r"\b",text,re.I))
        digits = re.sub(r"\D","",subject.get("phone") or "")[-10:]
        phone = bool(len(digits)==10 and digits in re.sub(r"\D","",text))
        address = re.findall(r"\b\d{2,6}\b",subject.get("formatted_address") or "")
        street = bool(address and address[0] in text)
        from urllib.parse import urlsplit
        host=(urlsplit(page['url']).hostname or '').lower()
        domain_name=re.sub(r'[^a-z0-9]','',host.split('.')[-2] if '.' in host else host)
        domain_match=sum(t in domain_name for t in names)/max(1,len(names))>=0.75
        if subject.get('_public_only'):
            def normalized(value):
                return ' '.join(re.findall(r'[a-z0-9]+', value.casefold()))
            street_line = normalized((subject.get('formatted_address') or '').split(',')[0])
            exact_street = bool(re.match(r'\d+ .*',street_line) and
                                ' '+street_line+' ' in ' '+normalized(text)+' ')
            exact_name = ' '+normalized(subject.get('business_name') or '')+' ' in ' '+normalized(text+' '+page.get('title',''))+' '
            matched = exact_name and location and (phone or exact_street)
        else:
            matched = overlap>=0.75 and (location or phone) and (domain_match or (phone and street)) and (len(names)>1 or phone or street)
        if matched:
            verified.append(page)
    if not verified:
        lookup=observation.get('map_lookup') or {}
        if not pages and lookup.get('state') in ('network_error','access_blocked','dependency_unavailable','identity_review'):
            return dict(base,state=lookup['state'],error=lookup.get('error') or '地图与官网定位尚未确认，查询记录已保存')
        if pages and all(p.get("error") or p.get('status',0)>=400 and p.get('status') not in (401,403,429) for p in pages):
            return dict(base,state="network_error",error="候选官网读取失败",page_errors=[{"url":p["url"],"error":p.get("error")} for p in pages])
        if any(p.get("blocked") or p.get('status') in (401,403,429) for p in pages):
            return dict(base,state="access_blocked",error="候选官网要求验证")
        return dict(base,state="identity_review" if pages else "not_found",error="官网名称与城市/电话证据不足" if pages else "公开检索未发现候选官网")
    from urllib.parse import urlsplit
    domains = {urlsplit(p["url"]).hostname.removeprefix("www.") for p in verified}
    if len(domains)>1:
        return dict(base,state="identity_review",error="多个域名均匹配，需人工确认",candidate_urls=[p["url"] for p in verified])
    primary = next((p for p in verified if p['url'].startswith('https://')), verified[0])
    base['confidence']='matched_public_business'
    base["website"] = f'{urlsplit(primary["url"]).scheme}://{urlsplit(primary["url"]).netloc}/'
    identity=_evidence("website",subject["business_name"],primary,"官网可见名称与城市或既有电话一致")
    identity['value']=base['website']
    base["evidence"].append(identity)
    city=subject.get('city','')
    if city and re.search(r'\b'+re.escape(city)+r'\b',primary.get('text',''),re.I):
        base['evidence'].append(_evidence('identity_city',city,primary,'官网可见城市与采集城市一致'))
    base['matched_business_name']=subject['business_name']
    base['matched_city']=subject.get('city','')
    base['source_address']=subject.get('formatted_address','')
    base['source_phone']=subject.get('phone','')
    if subject.get('_public_only'):
        categories = {
            'independent bookstore': r'\bindependent (?:bookstore|book shop)\b',
            'bookstore': r'\b(?:we are|is) (?:an? |the )?(?:used |local )?(?:bookstore|book shop)\b',
            'toy store': r'\b(?:we are|is) (?:an? |the )?(?:independent )?(?:toy store|toy shop)\b',
            'gift shop': r'\b(?:visit|browse|shop at) our gift shop\b',
            'museum gift shop': r'\bmuseum gift shop\b',
            'board game store': r'\b(?:we are|is) (?:an? |the )?(?:board game|tabletop game) store\b',
            'comic book store': r'\b(?:we are|is) (?:an? |the )?comic book (?:store|shop)\b',
            'record store': r'\b(?:we are|is) (?:an? |the )?(?:independent )?record (?:shop|store)\b',
            'antiques store': r'\b(?:we are|is) (?:an? |the )?(?:antique or vintage |antique[s]? )?(?:antique|antiques) (?:store|shop|dealer)\b',
            'art gallery': r'\b(?:we are|is) (?:an? |the )?(?:fine art |contemporary )?(?:art gallery|gallery)\b',
            'frame shop': r'\b(?:we offer|we specialize in) (?:high.quality )?(?:custom picture framing|custom framing)\b',
            'clothing boutique': r'\b(?:we are|is) (?:an? |the )?(?:clothing|fashion|women.s) boutique\b',
            'natural foods store': r'\b(?:we are|is) (?:an? |the )?(?:natural food[s]?|health food) (?:market|store)\b',
        }
        for category, pattern in categories.items():
            page = next((p for p in verified if p['url'].startswith('https://') and
                         re.search(pattern,p.get('text',''),re.I)),None)
            if page:
                match = re.search(pattern,page['text'],re.I)
                evidence = _evidence('business_category',match.group(),page,'已核实官网明确说明商家类别')
                base['evidence'].append({**evidence,'value':category})
                break
    # Closure notices on the site block readiness, even when a valid contact exists.
    if any(re.search(r"permanently closed|permanent closure|closed permanently|ceased trading",p.get("text",""),re.I) for p in verified):
        return dict(base,state="identity_review",error="官网出现永久关闭信息，营业状态待核实")
    emails = []
    for page in pages:
        if page.get("error") or page.get("blocked") or page.get('status',0)>=400 or urlsplit(page["url"]).hostname.removeprefix("www.") not in domains:
            continue
        contact_page = bool(re.search(r"contact|about|service|visit",page["url"],re.I))
        text = page.get("text","")
        candidates=[(email,None) for email in re.findall(r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9.-]+\.[A-Z]{2,}",text,re.I)]
        from urllib.parse import unquote
        for link in page.get('email_links',[]):
            if link.get('visible') is not True or not str(link.get('href','')).lower().startswith('mailto:'):continue
            address=unquote(link['href'][7:].split('?',1)[0])
            if re.fullmatch(r"[A-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Z0-9.-]+\.[A-Z]{2,}",address,re.I):
                candidates.append((address,link))
        for email,link in candidates:
            email=email.strip(".,;:").lower()
            local=email.split('@',1)[0]
            branded=bool(names and all(token in re.sub(r'[^a-z0-9]','',local) for token in names))
            local_key=re.sub(r'[^a-z0-9]','',local)
            email_domain=email.split('@',1)[1]
            city_key=re.sub(r'[^a-z0-9]','',subject.get('city','').lower())
            aliases={token for token in names if len(token)>=4}|({city_key} if len(city_key)>=4 else set())
            branch_alias=bool(email_domain in domains and any(local_key==alias+suffix for alias in aliases for suffix in ('','staff','store','shop','books','team','orders','contact')))
            role=branded or branch_alias or local_key in {'customerservice','customercontact','customercare','enquiries','inquiries'} or bool(re.match(r"^(info|hello|contact|sales|support|orders|weborders|customerservice|shop|store|office|owner|team|events|service)([._+-]|@)",email))
            if not role or re.search(r"example\.|noreply|no-reply|sentry|wixpress",email):
                continue
            at=text.lower().find(email)
            context=text[max(0,at-100):at+len(email)+100]
            if not link and not contact_page and not re.search(r"email|contact|get in touch|@",context,re.I):
                continue
            evidence_page=page
            if link:
                evidence_page={**page,'text':text+'\n公开联系链接：'+link.get('text','')+' '+email,'email_link':link['href']}
            emails.append((email,evidence_page))
    if emails:
        email,page=sorted(emails,key=lambda x:(0 if re.search(r"contact",x[1]["url"],re.I) else 1,len(x[0])))[0]
        base["email"]=email
        base["email_scope"]="business_general_not_branch_specific"
        base["evidence"].append(_evidence("email",email,page,"同一已核实官网公开展示的业务角色邮箱；不验证投递能力"))
        if page.get('email_link'):
            base['evidence'][-1].update(method='visible_mailto_link',href=page['email_link'])
    else:
        relevant=[]
        for page in pages:
            hosts={(urlsplit(page.get(key,'')).hostname or '').removeprefix('www.') for key in ('url','requested_url')}
            if hosts & domains:relevant.append(page)
        if any(page.get('blocked') or page.get('status') in (401,403,429) for page in relevant):
            return dict(base,state='access_blocked',error='官网已核实，但联系页面查询受限；邮箱尚未确认')
        if any(page.get('error') or (page.get('status') or 0)>=400 for page in relevant):
            return dict(base,state='network_error',error='官网已核实，但部分联系页面未能读取；邮箱尚未确认')
    if not emails and base['read_warnings']:
        return dict(base,state='network_error',error='联系页面未完整读完；邮箱尚未确认')
    if not emails:
        base['contact_form_present']=any(p.get('contact_form_present') and not p.get('error')
                                         and not p.get('blocked') and p.get('status',0)<400
                                         and (urlsplit(p['url']).hostname or '').removeprefix('www.') in domains
                                         for p in pages)
    return dict(base,state="complete" if emails else "no_public_email",error="" if emails else "已核实官网；已读页面未发现可核实公开业务角色邮箱")

class MerchantEnrichment:
    def __init__(self, source_db, evidence_db=DEFAULT_DB, *, timeout_seconds=18, max_attempts=3):
        self.source_db=Path(source_db).resolve()
        if not self.source_db.is_file():
            raise ValueError("商家来源数据库不存在")
        self.path=Path(evidence_db).resolve()
        if self.path==self.source_db:
            raise ValueError("补全证据库必须与商家来源库分离")
        self.path.parent.mkdir(parents=True,exist_ok=True)
        self.timeout_seconds=max(5,min(30,int(timeout_seconds)))
        self.max_attempts=max(1,min(5,int(max_attempts)))
        self.worker_error=''
        self.archive_subject = None
        with closing(self._db()) as db, db:
            db.executescript('''CREATE TABLE IF NOT EXISTS enrichment_jobs(id TEXT PRIMARY KEY,created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS enrichment_items(job_id TEXT NOT NULL,merchant_id INTEGER NOT NULL,state TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0,next_attempt REAL NOT NULL DEFAULT 0,lease_until REAL NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,hints_json TEXT NOT NULL,result_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY(job_id,merchant_id));
            CREATE TABLE IF NOT EXISTS enrichment_attempts(id INTEGER PRIMARY KEY,job_id TEXT NOT NULL,merchant_id INTEGER NOT NULL,
                observed_at TEXT NOT NULL,observation_json TEXT NOT NULL,result_json TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS enrichment_membership(job_id TEXT NOT NULL,owner_job_id TEXT NOT NULL,merchant_id INTEGER NOT NULL,
                PRIMARY KEY(job_id,merchant_id));
            INSERT OR IGNORE INTO enrichment_membership SELECT job_id,job_id,merchant_id FROM enrichment_items;
            CREATE INDEX IF NOT EXISTS enrichment_state ON enrichment_items(state,next_attempt);''')

    def _db(self):
        db=sqlite3.connect(self.path,timeout=15)
        db.row_factory=sqlite3.Row
        return db

    def _subjects(self, ids):
        # SQLite on this macOS volume rejects mode=ro WAL connections. query_only
        # prevents every write; never execute migrations or change source PRAGMAs.
        with closing(sqlite3.connect(self.source_db,timeout=10)) as db:
            db.row_factory=sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            marks=','.join('?' for _ in ids)
            subjects = {r["id"]:dict(r) for r in db.execute(f"SELECT id,business_name,formatted_address,phone,city,state,website FROM lead_discovery_results WHERE id IN ({marks})",ids)}
            if self.archive_subject is not None:
                subjects.update((key,self.archive_subject(key)) for key in ids if archive_id(key))
            return subjects

    def submit(self, merchant_ids, website_hints=None, *, job_id=None):
        ids=list(dict.fromkeys(merchant_ids))
        if not ids or len(ids)>100 or any(not (type(i) is int and i>0 or
                                              self.archive_subject is not None and archive_id(i)) for i in ids):
            raise ValueError("请选择 1–100 条有效商家记录")
        subjects=self._subjects(ids)
        if set(subjects)!=set(ids):
            raise ValueError("所选商家记录不存在")
        hints=website_hints or {}
        job_id=job_id or str(uuid.uuid4())
        with closing(self._db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute("SELECT 1 FROM enrichment_jobs WHERE id=?",(job_id,)).fetchone():
                linked=db.execute('''SELECT m.merchant_id,i.merchant_id AS receipt
                    FROM enrichment_membership m LEFT JOIN enrichment_items i
                    ON i.job_id=m.owner_job_id AND i.merchant_id=m.merchant_id WHERE m.job_id=?''',(job_id,)).fetchall()
                if {row['merchant_id'] for row in linked}!=set(ids) or any(row['receipt'] is None for row in linked):
                    raise ValueError('已保存的联系方式任务与商家回执不一致')
                return job_id
            db.execute("INSERT INTO enrichment_jobs VALUES(?,?)",(job_id,_now()))
            for merchant_id in ids:
                prior=db.execute("SELECT * FROM enrichment_items WHERE merchant_id=? ORDER BY updated_at DESC",(merchant_id,)).fetchall()
                reusable=next((r for r in prior if r['state'] in {'queued','running'}),None)
                if reusable is None:
                    reusable=next((r for r in prior if json.loads(r['result_json']).get('website')),None)
                if reusable is not None:
                    db.execute("INSERT INTO enrichment_membership VALUES(?,?,?)",(job_id,reusable['job_id'],merchant_id))
                    continue
                value=hints.get(merchant_id,hints.get(str(merchant_id),[]))
                value=[value] if isinstance(value,str) else list(value)
                existing=subjects[merchant_id].get('website')
                if existing and existing not in value:
                    value.insert(0,existing)
                db.execute("INSERT INTO enrichment_items(job_id,merchant_id,state,updated_at,hints_json) VALUES(?,?,'queued',?,?)",(job_id,merchant_id,_now(),json.dumps(value[:3])))
                db.execute("INSERT INTO enrichment_membership VALUES(?,?,?)",(job_id,job_id,merchant_id))
        return job_id

    def _observe(self, subject, hints):
        runtime=resolve_browser_runtime(ROOT)
        if runtime['error']:
            return {'hinted':bool(hints),'status':'dependency_unavailable','error':runtime['error']}
        started=time.monotonic();map_lookup=subject.get('_prior_map_lookup') if hints else None
        if not hints and not subject.get('_public_only') and subject.get('city') and subject.get('state')=='WA':
            from merchant_map_lookup import resolve_map_website
            map_lookup=resolve_map_website(subject,self.path.parent/'email-map-lookups',budget_seconds=60)
            if map_lookup.get('state')=='identity_review':
                return {'hinted':False,'pages':[],'map_lookup':map_lookup}
            hints=map_lookup.get('hints',[]) or hints
        payload={"subject":subject,"hints":hints,"timeout_ms":self.timeout_seconds*1000,"executable":runtime['executable']}
        remaining=max(1,180-(time.monotonic()-started))
        execution=run_browser_script(_BROWSER,payload,runtime,remaining)
        def annotate(value):
            value['hinted']=bool(hints)
            if map_lookup:
                value['map_lookup']=map_lookup
                if map_lookup.get('hints'):
                    value['discovery_method']='maps_website_discovery'
                    value['map_evidence']=map_lookup.get('evidence',[])
            return value
        if execution['status']=='dependency_unavailable':
            return annotate({'status':'dependency_unavailable','error':execution['error']})
        if execution['timed_out']:
            pages=[]
            for line in execution['stdout'].splitlines():
                try:
                    checkpoint=json.loads(line)
                    if isinstance(checkpoint.get('checkpoint_page'),dict):pages.append(checkpoint['checkpoint_page'])
                except (ValueError,AttributeError):pass
            if pages:
                return annotate({'pages':pages,
                        'read_warnings':['本次达到读取时限，仅依据已成功读取的官网页面核查；未读部分仍待查询。']})
            return annotate({"error":"public_browser_timeout: 单商家达到 180 秒上限"})
        out,err=execution['stdout'],execution['stderr']
        try:
            value=json.loads(out.strip().splitlines()[-1])
            return annotate(value)
        except (ValueError,IndexError):
            return annotate({"error":"public_browser_failure: "+(err or out)[-700:]})

    def run_pending(self, limit=3, job_id=None):
        completed=[]
        for _ in range(max(0,min(20,int(limit)))):
            with closing(self._db()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                now=time.time()
                db.execute("UPDATE enrichment_items SET state='network_error',next_attempt=?,lease_until=0 WHERE state='running' AND lease_until<?",(now,now))
                row=db.execute("""SELECT i.* FROM enrichment_items i
                    WHERE (i.state='queued' OR (i.state IN ('network_error','dependency_unavailable')
                        AND i.next_attempt<=? AND i.attempts<? AND NOT EXISTS (
                            SELECT 1 FROM enrichment_items proven WHERE proven.merchant_id=i.merchant_id
                            AND proven.job_id<>i.job_id AND coalesce(json_extract(proven.result_json,'$.website'),'')<>''
                            AND (proven.state IN ('complete','no_public_email') OR
                                 json_extract(proven.result_json,'$.retained_verified_result')=1))))
                    AND NOT EXISTS (SELECT 1 FROM enrichment_items active WHERE active.merchant_id=i.merchant_id
                        AND active.job_id<>i.job_id AND active.state='running')
                    AND (? IS NULL OR EXISTS(SELECT 1 FROM enrichment_membership m WHERE m.job_id=?
                        AND m.owner_job_id=i.job_id AND m.merchant_id=i.merchant_id))
                    ORDER BY i.updated_at,i.merchant_id LIMIT 1""",(now,self.max_attempts,job_id,job_id)).fetchone()
                if not row:
                    break
                db.execute("UPDATE enrichment_items SET state='running',attempts=attempts+1,lease_until=?,updated_at=? WHERE job_id=? AND merchant_id=?",(now+210,_now(),row['job_id'],row['merchant_id']))
            try:
                subject=self._subjects([row['merchant_id']])[row['merchant_id']]
                prior=json.loads(row['result_json'])
                hints = json.loads(row['hints_json'])
                if archive_id(row['merchant_id']) and hints != [subject['website']]:
                    raise ValueError('官网或商家资料已改变，请用当前资料重试。')
                if prior.get('map_lookup',{}).get('hints') and hints:
                    subject['_prior_map_lookup']=prior['map_lookup']
                observation=self._observe(subject,hints)
                result=assess(subject,observation)
                if 'dependency_unavailable' in result.get('error',''):
                    result['state']='dependency_unavailable'
                result.update(merchant_id=subject['id'],business_name=subject['business_name'],city=subject['city'])
            except Exception as exc:
                observation={"error":str(exc)[:700]}
                result={"state":"network_error","error":str(exc)[:700],"website":"","email":"","evidence":[]}
            # Persist bounded page metadata and field evidence, not full site copies.
            audit={**observation,"pages":[{k:v for k,v in p.items() if k!='text'}|{"text_sha256":hashlib.sha256(p.get('text','').encode()).hexdigest(),"text_length":len(p.get('text',''))} for p in observation.get('pages',[])]}
            if audit.get('search'):
                audit['search']={k:v for k,v in audit['search'].items() if k!='text'}
            audit['searches']=[{k:v for k,v in s.items() if k!='text'} for s in audit.get('searches',[])]
            stamp=_now()
            previous=json.loads(row['result_json'])
            if previous.get('website') and not result.get('website'):
                result={**previous,'state':result['state'],'error':result.get('error',''),
                        'retained_verified_result':True,'last_attempt':result}
            with closing(self._db()) as db, db:
                discovered=observation.get('map_lookup',{}).get('hints')
                if discovered and not json.loads(row['hints_json']):
                    db.execute('UPDATE enrichment_items SET hints_json=? WHERE job_id=? AND merchant_id=?',
                               (json.dumps(discovered),row['job_id'],row['merchant_id']))
                db.execute("UPDATE enrichment_items SET state=?,result_json=?,next_attempt=?,lease_until=0,updated_at=? WHERE job_id=? AND merchant_id=?",(result['state'],json.dumps(result,ensure_ascii=False),time.time()+min(900,30*2**row['attempts']),stamp,row['job_id'],row['merchant_id']))
                db.execute("INSERT INTO enrichment_attempts(job_id,merchant_id,observed_at,observation_json,result_json) VALUES(?,?,?,?,?)",(row['job_id'],row['merchant_id'],stamp,json.dumps(audit,ensure_ascii=False),json.dumps(result,ensure_ascii=False)))
            completed.append(result)
        return completed

    def snapshot(self, job_id=None, *, merchant_id=None):
        with closing(self._db()) as db, db:
            rows=db.execute("""SELECT i.* FROM enrichment_items i WHERE (? IS NULL OR i.merchant_id=?)
                AND (? IS NULL OR EXISTS(SELECT 1 FROM enrichment_membership m WHERE m.job_id=?
                    AND m.owner_job_id=i.job_id AND m.merchant_id=i.merchant_id)) ORDER BY updated_at DESC,i.merchant_id""",
                (merchant_id,merchant_id,job_id,job_id)).fetchall()
        if job_id is None:
            grouped={}
            for row in rows:
                grouped.setdefault(row['merchant_id'],[]).append(row)
            selected=[]
            for history in grouped.values():
                # Live ownership must stay visible even when another attempt has
                # older verified fields. Preserve that evidence inside the live
                # item instead of hiding the currently running attempt.
                current=dict(next((r for r in history if r['state'] in ('queued','running')),history[0]))
                result=json.loads(current['result_json'])
                prior=next((json.loads(r['result_json']) for r in history
                            if json.loads(r['result_json']).get('website') and
                            (r['state'] in ('complete','no_public_email') or
                             json.loads(r['result_json']).get('retained_verified_result'))),None)
                if prior and not result.get('website'):
                    latest={**result,'state':current['state']}
                    if current['state'] in ('queued','running'):
                        latest['error']=''
                    result={**prior,'state':current['state'],'retained_verified_result':True,
                            'last_attempt':latest,'error':latest.get('error','')}
                elif current['state'] in ('queued','running') and result.get('retained_verified_result'):
                    result['last_attempt']={'state':current['state'],'error':''}
                current['result_json']=json.dumps(result,ensure_ascii=False)
                selected.append(current)
            rows=selected
        items=[]
        for row in rows:
            item=dict(row)
            item['result']=json.loads(item.pop('result_json'))
            item.pop('hints_json')
            item['retryable']=item['state'] in RETRYABLE and item['attempts']<self.max_attempts
            item['can_retry_manually']=item['state']!='running'
            items.append(item)
        return {"job_id":job_id,"items":items,"counts":dict(Counter(i['state'] for i in items)),"total":len(items),"updated_at":_now(),"worker_error":self.worker_error}

    def attempts_for(self, merchant_id):
        with closing(self._db()) as db:
            rows = db.execute(
                """SELECT job_id, observed_at, observation_json, result_json
                   FROM enrichment_attempts WHERE merchant_id=? ORDER BY id DESC""",
                (merchant_id,),
            ).fetchall()
        return [
            {'job_id': row['job_id'], 'observed_at': row['observed_at'],
             'error': json.loads(row['result_json']).get('error', ''),
             'pages': [{key: page[key] for key in ('requested_url', 'error') if key in page}
                       for page in (json.loads(row['observation_json']).get('pages') or [])
                       if isinstance(page, dict)]}
            for row in rows
        ]

    def retry(self, job_id, merchant_id, *, rediscover=False, website=''):
        with closing(self._db()) as db, db:
            membership=db.execute("SELECT owner_job_id FROM enrichment_membership WHERE job_id=? AND merchant_id=?",(job_id,merchant_id)).fetchone()
            if membership:
                job_id=membership['owner_job_id']
            row=db.execute("SELECT state FROM enrichment_items WHERE job_id=? AND merchant_id=?",(job_id,merchant_id)).fetchone()
            if not row:
                raise ValueError("补全任务不存在")
            if row['state']=='running':
                raise ValueError("商家正在补全中")
            if db.execute("SELECT 1 FROM enrichment_items WHERE merchant_id=? AND state IN ('queued','running') AND job_id<>?",(merchant_id,job_id)).fetchone():
                raise ValueError("该商家已有补充任务正在排队或执行，请等待完成")
            db.execute("UPDATE enrichment_items SET state='queued',attempts=0,next_attempt=0,updated_at=? WHERE job_id=? AND merchant_id=?",(_now(),job_id,merchant_id))
            if rediscover:
                db.execute("UPDATE enrichment_items SET hints_json='[]' WHERE job_id=? AND merchant_id=?",(job_id,merchant_id))
            elif website:
                db.execute("UPDATE enrichment_items SET hints_json=? WHERE job_id=? AND merchant_id=?",
                           (json.dumps([website]),job_id,merchant_id))

    def worker(self, stop_event):
        while not stop_event.is_set():
            try:
                if not self.run_pending(limit=1):
                    stop_event.wait(1)
                self.worker_error=''
            except Exception as exc:
                self.worker_error=f'{type(exc).__name__}: {str(exc)[:300]}'
                stop_event.wait(5)


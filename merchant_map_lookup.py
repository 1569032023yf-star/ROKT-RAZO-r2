"""Resolve a legacy merchant's website from an actual public Maps place panel.

This wraps MapsDiscovery; it is not another scraper. No source DB is opened.
"""
from __future__ import annotations

from pathlib import Path
import re
import unicodedata

from maps_discovery import MapsDiscovery, canonical_place_url, website_from_authority


_LEGAL={'the','and','of','llc','inc','incorporated','corp','corporation','ltd','limited','company'}
_GENERIC={'book','books','bookseller','booksellers','toy','toys','game','games','gift','gifts','shop','store'}
_STREET={
    'street':'st','avenue':'ave','av':'ave','road':'rd','drive':'dr','boulevard':'blvd',
    'lane':'ln','court':'ct','place':'pl','parkway':'pkwy','terrace':'ter','highway':'hwy',
    'square':'sq','north':'n','south':'s','east':'e','west':'w','northeast':'ne',
    'northwest':'nw','southeast':'se','southwest':'sw',
}


def _words(value):
    text=unicodedata.normalize('NFKD',str(value or '')).encode('ascii','ignore').decode().lower()
    return re.findall(r'[a-z0-9]+',text)


def _name_tokens(value):
    return {w for w in _words(value) if w not in _LEGAL and len(w)>1}


def _name_match(left,right):
    wanted,found=_name_tokens(left),_name_tokens(right)
    if not wanted or not found:return False
    common=wanted&found
    distinctive=wanted-_GENERIC
    return (len(common)/len(wanted)>=0.75 and len(common)/len(found)>=0.5 and
            len(common)>=min(2,len(wanted)) and (bool(common&distinctive) or (not distinctive and wanted==found)))


def _address_parts(value):
    # Unit/suite never substitutes for a house number or a different street.
    line=str(value or '').split(',')[0]
    line=re.split(r'\s+(?:#|suite\b|ste\b|unit\b|apt\b|floor\b|fl\b)',line,1,flags=re.I)[0]
    words=_words(line)
    if not words or not re.fullmatch(r'\d+[a-z]?',words[0]):return '',()
    street=[]
    for word in words[1:]:
        word=re.sub(r'^(\d+)(?:st|nd|rd|th)$',r'\1',word)
        street.append(_STREET.get(word,word))
    return words[0],tuple(street)


def _phone(value):
    digits=re.sub(r'\D','',str(value or ''))
    if len(digits)==11 and digits.startswith('1'):digits=digits[1:]
    return digits if len(digits)==10 else ''


def _state(value):
    text=str(value or '').strip().upper()
    return 'WA' if text=='WASHINGTON' else text


def _location_matches(result,city,state):
    # Use the observed address as well as adapter fields; never infer from query.
    address=result.get('formatted_address','')
    match=re.search(r',\s*([^,]+),\s*(WA|Washington)\s+\d{5}(?:-\d{4})?\b',address,re.I)
    return bool(match and match.group(1).strip().casefold()==city.casefold() and
        _state(match.group(2))==state and str(result.get('city','')).casefold()==city.casefold() and
        _state(result.get('state'))==state)


def match_map_candidates(subject,results):
    """Pure offline identity matching, also used by the live adapter wrapper."""
    name=subject.get('business_name','');city=str(subject.get('city','')).strip();state=_state(subject.get('state'))
    source_house,source_street=_address_parts(subject.get('formatted_address',''))
    source_phone=_phone(subject.get('phone',''))
    decisions=[];plausible=[];accepted=[];seen=set()
    for row in results:
        metadata=row.get('raw_payload',{})
        single_panel=(metadata.get('source_url_kind')=='single_place_search_panel' and metadata.get('source_url_verified') is True and metadata.get('detail_status')=='ok')
        maps_url=canonical_place_url(row.get('source_url','') or metadata.get('maps_url',''),allow_single_search_panel=single_panel)
        key=row.get('provider_result_id') or maps_url
        if not key or key in seen:continue
        seen.add(key)
        decision={'business_name':row.get('business_name',''),'maps_url':maps_url,
                  'formatted_address':row.get('formatted_address',''),'phone':row.get('phone','')}
        reason=''
        if not maps_url:reason='real_maps_place_url_missing'
        elif row.get('raw_payload',{}).get('detail_status')!='ok':reason='maps_detail_unconfirmed'
        elif not _name_match(name,row.get('business_name','')):reason='business_name_mismatch'
        elif not _location_matches(row,city,state):reason='city_or_state_unconfirmed_or_mismatched'
        if reason:
            decisions.append({**decision,'reason':reason});continue
        plausible.append(row)
        house,street=_address_parts(row.get('formatted_address',''))
        phone_match=bool(source_phone and source_phone==_phone(row.get('phone','')))
        if source_house:
            if house and source_house!=house:reason='house_number_conflict'
            elif not house or not source_street or not street:reason='street_address_incomplete'
            elif source_street!=street:reason='street_or_direction_conflict'
            else:strength='address_match'
        elif source_phone and phone_match:strength='phone_match_without_source_address'
        else:reason='source_address_and_phone_insufficient'
        if reason:
            decisions.append({**decision,'reason':reason,'phone_matched':phone_match});continue
        raw=row.get('raw_payload',{})
        authority=raw.get('authority_url','')
        website,website_kind=website_from_authority(authority)
        if not website or website!=row.get('website',''):
            decisions.append({**decision,'reason':'official_authority_website_missing_or_unconfirmed'});continue
        record={**decision,'website':website,'match_strength':strength,'phone_matched':phone_match,'row':row,'website_kind':website_kind}
        accepted.append(record);decisions.append({k:v for k,v in record.items() if k!='row'})
    if not source_house and len(plausible)>1:
        return {'hints':[],'evidence':[],'state':'identity_review','error':'缺少源门店地址且地图存在多个同名/同品牌门店，不能仅按总部电话选择。','candidates':decisions}
    if len(accepted)!=1:
        conflict=any(d.get('reason') in ('house_number_conflict','street_or_direction_conflict') for d in decisions)
        return {'hints':[],'evidence':[],'state':'identity_review' if plausible else 'not_found',
                'error':('地图候选地址与原记录不一致，需先核对，未自动采用官网。' if conflict else '地图本轮有界样本没有唯一、地址明确匹配的官网门店。'),'candidates':decisions}
    chosen=accepted[0];row=chosen['row']
    fields=['business_name','city','state']+(['house_number','street'] if chosen['match_strength']=='address_match' else [])
    if chosen['phone_matched']:fields.append('phone')
    evidence={'field':'website','value':chosen['website'],'url':chosen['maps_url'],
        'method':'public_maps_authority_identity_match','observed_at':row.get('fetched_at',''),
        'matched_fields':fields,'matched_business_name':row['business_name'],
        'matched_address':row.get('formatted_address',''),'observed_phone':row.get('phone',''),
        'phone_matched':chosen['phone_matched'],'website_kind':chosen['website_kind']}
    return {'hints':[chosen['website']],'evidence':[evidence],'state':'resolved','error':'','candidates':decisions}


def resolve_map_website(subject,cache_dir,budget_seconds=60):
    """Bounded exact-name Maps lookup; returns verified identity hints, never writes DB.

    The budget includes the adapter's 25-second process-cleanup reserve. Budgets
    below 40s cannot fit its 15s minimum work window and are skipped honestly.
    """
    city=str(subject.get('city','')).strip();state=_state(subject.get('state'))
    name=re.sub(r'(?:[,\s]+(?:LLC|INC\.?|INCORPORATED|CORP\.?|LTD\.?))+\s*$','',str(subject.get('business_name','')),flags=re.I).strip()
    if not name or not city or state!='WA':
        return {'hints':[],'evidence':[],'state':'identity_review','error':'地图定位需要有效商家名、城市及 WA 来源。'}
    budget=min(180,int(budget_seconds))
    if budget<40:
        return {'hints':[],'evidence':[],'state':'budget_exhausted','error':'剩余预算不足以安全完成地图定位与进程清理。'}
    try:
        source=MapsDiscovery(cache_dir=Path(cache_dir),max_results=3,max_scrolls=3,budget_seconds=budget-25)
        run=source.collect_city(city,state,families=(name,),max_results_per_query=3)
    except (OSError,ValueError,TypeError) as exc:
        return {'hints':[],'evidence':[],'state':'network_error','error':f'地图定位未完成：{type(exc).__name__}'}
    metadata={'maps_status':run['status'],'cache_file':run.get('evidence_file',''),
              'coverage':run.get('coverage',''),'queries':run.get('queries',[])}
    if run['status'] in {'access_blocked','network_error','dependency_unavailable'}:
        return {'hints':[],'evidence':[],'state':run['status'],'error':'; '.join(str(e.get('error','')) for e in run.get('errors',[])) or '地图来源当前不可读。',**metadata}
    if not run.get('results') and (run.get('errors') or not any(q.get('terminal_evidence')=='no_results' for q in run.get('queries',[]))):
        return {'hints':[],'evidence':[],'state':'network_error','error':'地图页面未能完整读取，不能当作没有匹配商家。',**metadata}
    return {**match_map_candidates(subject,run.get('results',[])),**metadata}

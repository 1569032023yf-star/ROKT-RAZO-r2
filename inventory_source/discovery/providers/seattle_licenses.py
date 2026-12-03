"""Washington city searches within Seattle's public active-license register."""
import hashlib
import json
import time
from urllib.error import URLError, HTTPError
from urllib.parse import urlencode
from urllib.request import urlopen

from discovery.models import PlaceSearchResult, ProviderPage
from discovery.providers.base import SearchProvider

API = 'https://data.seattle.gov/resource/wnbq-64tb.json'
SECTORS = {'toy store': '459120', 'gift shop': '459420', 'bookstore': '459210'}
FIELDS = 'city_account_number,trade_name,business_legal_name,city,state,naics_code,naics_description,street_address,business_phone,zip'
RETAIL_TYPES = {'459120':'store','459420':'gift_shop','459210':'book_store'}


def records(params, observe=None):
    url = API + '?' + urlencode(params)
    for attempt in range(3):
        if observe:
            observe(dict(phase="fetching_source",outcome="started",attempt=attempt+1))
        try:
            with urlopen(url, timeout=30) as response:
                value = json.load(response)
                status=response.status
            if not isinstance(value,list):
                raise ValueError('营业执照来源返回格式错误')
            if observe:
                observe(dict(phase="fetching_source",outcome="received",attempt=attempt+1,http_status=status,rows=len(value)))
            break
        except (URLError, TimeoutError, ConnectionError) as error:
            if observe:
                observe(dict(phase="fetching_source",outcome="error",attempt=attempt+1,error=str(error)[:500]))
            if isinstance(error, HTTPError) and error.code not in (429, 500, 502, 503, 504):
                raise
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)
    if not isinstance(value, list):
        raise ValueError('营业执照来源返回格式错误')
    return value


class SeattleLicenses(SearchProvider):
    provider_name = 'seattle_active_licenses'
    authoritative_cursor = True

    def __init__(self, city, state, archive, observe=None):
        if state != 'WA':
            raise ValueError('该来源仅开放华盛顿州城市')
        self.city, self.state = city, state
        locality = city.upper().replace("'", "''")
        where = f"upper(city)='{locality}' AND upper(state)='WA' AND naics_code IN ('459120','459420','459210')"
        count = int(records({'$where':where,'$select':'count(*) AS n'},observe)[0]['n'])
        self.rows = []
        cursor = ''
        while True:
            predicate = where + (f" AND city_account_number>'{cursor}'" if cursor else '')
            page = records({'$where':predicate,'$select':FIELDS,'$order':'city_account_number','$limit':500},observe)
            for row in page:
                key = row['city_account_number']
                if not key.isdigit() or key <= cursor or row['city'].upper() != city.upper() or row['state'].upper() != state:
                    raise ValueError('来源记录城市或分页键不一致')
                cursor = key
                self.rows.append(row)
            if len(page) < 500:
                break
        if len(self.rows) != count:
            raise ValueError('采集期间来源数量发生变化，未确认完整')
        payload=json.dumps({'url':API,'filter':where,'source_count':count,'rows':self.rows},ensure_ascii=False)
        archive.write_text(payload,encoding='utf-8')
        if observe:
            observe(dict(phase='source_saved',outcome='snapshot',rows=count,sha256=hashlib.sha256(payload.encode()).hexdigest()))

    def search_places(self, query, city, state, page_cursor='', page_size=20):
        if (city,state) != (self.city,self.state):
            raise ValueError('来源城市不匹配')
        family = query.removesuffix(f' {city} {state}')
        matches = []
        for row in self.rows:
            name = row.get('trade_name') or row['business_legal_name']
            if row['naics_code'] != SECTORS.get(family) and family.casefold() not in name.casefold():
                continue
            key = row['city_account_number']
            matches.append(PlaceSearchResult(self.provider_name,key,'seattle-license:'+key,name,
                ', '.join(str(row.get(k) or '') for k in ('street_address','city','state','zip') if row.get(k)),city,state,
                country='US',phone=row.get('business_phone',''),postal_code=row.get('zip',''),
                primary_type=row['naics_description'],types=[RETAIL_TYPES[row['naics_code']]],source_query=query,
                source_url=API+'?'+urlencode({'city_account_number':key,'$select':FIELDS}),
                raw_payload={'license_number':key,'naics':row['naics_code']}))
        start = int(page_cursor or 0)
        end = start + page_size
        return ProviderPage(self.provider_name,query,city,state,page_cursor,matches[start:end],
                            str(end) if end < len(matches) else '')

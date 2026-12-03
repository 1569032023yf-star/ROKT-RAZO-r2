
"""Shared merchant-list and historical evidence projection for the local workbench."""
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import re
import sqlite3
from urllib.parse import urlsplit

ARCHIVE_NAME = 'historical-archive.sqlite3'
SOCIAL_DOMAINS = ('facebook.com', 'instagram.com', 'linkedin.com', 'tiktok.com',
                  'youtube.com', 'pinterest.com', 'x.com', 'twitter.com')
EXCLUDED = ('outside_active_city', 'location_review', 'rejected', 'history_blocked')


def text(value):
    return value.strip() if isinstance(value, str) else ''


def business_key(value):
    return ' '.join(text(value).casefold().split())


def social_url(value):
    try:
        url = urlsplit(text(value))
        host = url.hostname or ''
        return url.scheme in ('http', 'https') and any(host == d or host.endswith('.' + d) for d in SOCIAL_DOMAINS)
    except ValueError:
        return False


def same_identity(live, raw, record):
    pairs = ((live['business_name'], raw.get('business_name') or record['canonical_name']),
             (live['formatted_address'], raw.get('formatted_address')),
             (live['city'], raw.get('city')), (live['state'], raw.get('state')))
    return all(business_key(a) and business_key(a) == business_key(b) for a, b in pairs)


def index_archive(db, records, inventory, manifest_hash):
    db.executescript("""
        CREATE TABLE archive_revision(digest TEXT PRIMARY KEY);
        CREATE TABLE merchant_records(
            record_id TEXT PRIMARY KEY REFERENCES records, live_id INTEGER,
            business_name TEXT NOT NULL, city TEXT NOT NULL, state TEXT NOT NULL, email TEXT NOT NULL,
            website TEXT NOT NULL, social TEXT NOT NULL, address TEXT NOT NULL, phone TEXT NOT NULL,
            conflict INTEGER NOT NULL, observed_at TEXT NOT NULL);
        CREATE INDEX merchant_archive_city ON merchant_records(state,city);
        CREATE INDEX merchant_archive_link ON merchant_records(live_id);
        CREATE INDEX merchant_source_ref ON refs(record_id,source_id,locator);
        CREATE TABLE merchant_supplements(record_id TEXT NOT NULL REFERENCES merchant_records,
            revision INTEGER NOT NULL, changed_at TEXT NOT NULL, payload TEXT NOT NULL,
            PRIMARY KEY(record_id,revision));
        CREATE TABLE archived_city_receipts(source_id TEXT NOT NULL, locator TEXT NOT NULL,
            city TEXT NOT NULL, state TEXT NOT NULL, completed_at TEXT NOT NULL,
            payload TEXT NOT NULL, PRIMARY KEY(source_id,locator));
    """)
    with closing(sqlite3.connect(inventory.resolve().as_uri() + '?mode=ro', uri=True)) as live:
        live.row_factory = sqlite3.Row
        matches = defaultdict(list)
        for row in live.execute("SELECT id,provider,provider_result_id,business_name,formatted_address,city,state FROM lead_discovery_results WHERE provider_result_id<>''"):
            matches[row['provider'], row['provider_result_id']].append(row)
    db.execute('INSERT INTO archive_revision VALUES(?)', (manifest_hash,))
    for record_id, (_, record) in records.items():
        raw = record['raw_fields']
        candidates = matches[raw.get('provider'), raw.get('provider_result_id')]
        linked = (candidates[0]['id'] if len(candidates) == 1 and same_identity(candidates[0], raw, record)
                  and record['record_kind'] == 'lead_discovery_results' else None)
        website = next((text(raw.get(k)) for k in ('official_website', 'website', 'url') if text(raw.get(k))), '')
        social = next((text(raw.get(k)) for k in ('social_url', 'facebook_url', 'instagram_url', 'instagram', 'facebook')
                       if social_url(raw.get(k))), '')
        if social_url(website):
            social, website = website, ''
        email = next((text(raw.get(k)) for k in ('email', 'primary_outreach_email', 'manual_found_email', 'official_email', 'website_email')
                      if text(raw.get(k)) and text(raw.get(k)).upper() != 'UNKNOWN'), '')
        db.execute('INSERT INTO merchant_records VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                   (record_id, linked, text(record['canonical_name']), text(record['canonical_city']),
                    text(record['canonical_state']), email, website, social, text(raw.get('formatted_address')),
                    text(raw.get('phone')), int('POSSIBLE_FIELD_CONFLICT_REVIEW' in record['flags']),
                    next((text(raw.get(k)) for k in ('discovered_at','collected_at','seen_at','fetched_at') if text(raw.get(k))), '')))


class MerchantWorkspace:
    def __init__(self, mail, archive):
        self.mail = mail
        self.archive = archive

    def _archive(self, write=False):
        db = sqlite3.connect(self.archive.resolve().as_uri() + ('?mode=rw' if write else '?mode=ro'), uri=True)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def list(self, items, runs):
        live_items = {i['merchant_id']: i for i in items}
        with closing(self.mail.connect()) as db:
            rows = [classify({**self.mail.contact(db, row['id']), 'state': row['state'], 'primary_type': row['primary_type'],
                     'enrichment': live_items.get(row['id'])})
                    for row in db.execute("SELECT r.id,q.state,r.primary_type FROM lead_discovery_results r JOIN retail_city_queue q ON q.id=r.active_city_id ORDER BY r.id DESC")]
            for row in rows:
                if row['validation_status'] == 'location_review' and self.source_review(row['id'],db=db)['resolved']:
                    row.update(classify({**row, 'validation_status':'email_extraction_pending'}))
        cities = {}
        for run in runs:
            if run['status'] != 'finished' or not run.get('finished_at'):
                continue
            key = run['state'], run['city']
            city = cities.setdefault(key, {'state': key[0], 'city':key[1], 'finished_at':'',
                                           'receipts': 0, 'coverage': [], 'bounded': False})
            city['receipts'] += 1
            city['finished_at'] = max(city['finished_at'], run['finished_at'])
            city['bounded'] |= run.get('source') == 'browser_maps'
            if run.get('coverage') and run['coverage'] not in city['coverage']:
                city['coverage'].append(run['coverage'])
        if self.archive.is_file():
            with closing(self._archive()) as db:
                rows.extend(self._historical(row) for row in db.execute("""
                    SELECT m.*,s.payload supplement,s.revision FROM merchant_records m LEFT JOIN merchant_supplements s
                        ON s.record_id=m.record_id AND s.revision=(SELECT max(revision) FROM merchant_supplements WHERE record_id=m.record_id)
                    ORDER BY m.observed_at DESC,m.record_id
                """))
                for row in db.execute("""
                    SELECT city,state,count(*) receipts,max(completed_at) finished_at
                    FROM archived_city_receipts GROUP BY city,state
                """):
                    key = row['state'],row['city']
                    city = cities.setdefault(key, {'state':key[0],'city':key[1],'finished_at':'',
                                                   'receipts':0,'coverage':[],'bounded':False})
                    city['finished_at'] = max(city['finished_at'], row['finished_at'])
                    city['receipts'] += row['receipts']
                    city['coverage'].append('有完成回执的采集轮次')
        summaries = defaultdict(lambda: [0, 0])
        for row in rows:
            key = row['state'], row['city']
            summaries[key][0] += 1
            summaries[key][1] += int(row['manual'])
        for key, city in cities.items():
            city['count'], city['manual_count'] = summaries[key]
        return {'rows': rows, 'cities': sorted(cities.values(), key=lambda row: (row['state'],row['city'])),
                'skipped': [{'city':r['city'],'state':r['state']} for r in runs if r['status']=='skipped']}

    @staticmethod
    def _historical(row):
        data = {'id': row['record_id'], 'live_id': row['live_id'], 'business_name': row['business_name'] or '名称未记录',
                'city': row['city'], 'state': row['state'], 'formatted_address': row['address'], 'phone': row['phone'],
                'email': row['email'], 'website': row['website'], 'social': row['social'], 'stage':'未登记',
                'notes':'', 'wecom':'', 'contact_name':'', 'verified':False, 'version':row['revision'] or 0, 'enrichment':None,
                'validation_status': 'location_review' if row['conflict'] else 'history_unverified'}
        if row['supplement']:
            data.update(json.loads(row['supplement']))
        return classify(data)

    def history_detail(self, record_id):
        if not self.archive.is_file():
            raise ValueError('没有找到商家资料')
        with closing(self._archive()) as db:
            rows = db.execute("""
                SELECT m.*,s.payload supplement,s.revision FROM merchant_records m LEFT JOIN merchant_supplements s
                    ON s.record_id=m.record_id AND s.revision=(SELECT max(revision) FROM merchant_supplements WHERE record_id=m.record_id)
                WHERE m.record_id=? OR m.live_id=?
            """, (str(record_id), record_id if type(record_id) is int else -1)).fetchall()
            if type(record_id) is str and not rows:
                raise ValueError('没有找到商家资料')
            if type(record_id) is str:
                result = self._historical(rows[0])
            else:
                result = self.mail.get(record_id)
            result['history'] = [self._evidence(db, row['record_id']) for row in rows]
        return result

    def source_review(self, merchant_id, *, db=None):
        if db is None:
            with closing(self.mail.connect()) as connection:
                return self.source_review(merchant_id,db=connection)
        member_table = db.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_map_conflicts'").fetchone()
        if not member_table:
            return {'resolved':False,'pairs':[]}
        entries = db.execute("""
            SELECT c.result_json first_record, m.result_json second_record
            FROM dashboard_map_conflicts c JOIN dashboard_map_members m
            ON c.run_id=m.run_id AND c.merchant_id=m.merchant_id
            WHERE c.merchant_id=?
        """, (merchant_id,)).fetchall()
        records = [tuple(map(json.loads, entry)) for entry in entries]
        resolved = False
        if len(records) == 1:
            first, second = records[0]
            first_id, second_id = (record.get('provider_result_id','') for record in (first, second))
            required = ('business_name','formatted_address','city','state','phone','website')
            if (re.fullmatch(r'google_maps_observation_sha256:[0-9a-f]{64}',first_id)
                    and re.fullmatch(r'google_maps_data:0x[0-9a-f]+:0x[0-9a-f]+',second_id)
                    and all(record.get('provider')=='browser_maps' and record.get('raw_payload',{}).get('source_url_verified') is True
                            and record['raw_payload'].get('city_match')=='matched' for record in (first,second))
                    and first['raw_payload'].get('source_url_kind')=='single_place_search_panel'
                    and second['raw_payload'].get('source_url_kind')=='place_url'
                    and all(first.get(field) and first[field]==second.get(field) for field in required)):
                hits = db.execute("""SELECT provider_result_id,discovery_result_id FROM lead_discovery_hits
                    WHERE provider='browser_maps' AND provider_result_id IN (?,?)""",(first_id,second_id)).fetchall()
                owner = db.execute("""SELECT * FROM lead_discovery_results WHERE id=? AND provider='browser_maps'
                    AND validation_status='email_extraction_pending' AND provider_result_id IN (?,?)
                    AND NOT EXISTS (SELECT 1 FROM lead_discovery_results other WHERE other.provider='browser_maps'
                                    AND other.id<>? AND other.provider_result_id IN (?,?))""",
                    (merchant_id,first_id,second_id,merchant_id,first_id,second_id)).fetchone()
                resolved = (owner is not None and all(owner[field]==first[field] for field in required)
                            and {tuple(hit) for hit in hits} == {(first_id,merchant_id),(second_id,merchant_id)})
        fields = ('provider_result_id','business_name','formatted_address','phone','website','source_url')
        pairs = [[{key:record.get(key,'') for key in fields} |
                 {'identity_method':record.get('raw_payload',{}).get('identity_method','')}
                 for record in pair] for pair in records]
        return {'resolved':resolved,'pairs':pairs}

    @staticmethod
    def _evidence(db, record_id):
        raw = json.loads(db.execute('SELECT payload FROM records WHERE record_id=?', (record_id,)).fetchone()[0])
        refs = db.execute("""
            SELECT r.source_id,r.locator,s.payload FROM refs r JOIN sources s ON s.source_id=r.source_id
            WHERE r.record_id=? ORDER BY r.source_id,r.locator
        """, (record_id,)).fetchall()
        evidence = {}
        for ref in refs:
            lookups = [(ref['source_id'],ref['locator'])]
            lookups += [tuple(x) for x in db.execute('SELECT source_id,result_locator FROM explicit_links WHERE source_id=? AND lead_locator=?',
                                                     (ref['source_id'],ref['locator']))]
            for source, locator in lookups:
                for ev in db.execute("""
                    SELECT stream,line_no,kind,payload FROM evidence
                    WHERE source_id=? AND ((kind='联系方式' AND locator=?) OR (kind IN ('人工','发现') AND parent_locator=?))
                """, (source,locator,locator)):
                    evidence[ev['stream'],ev['line_no']] = {'kind':ev['kind'],'record':json.loads(ev['payload'])}
        for entry in list(evidence.values()):
            if entry['kind']!='人工':
                continue
            parent=entry['record']
            for ev in db.execute("SELECT * FROM evidence WHERE kind='联系方式' AND source_id=? AND locator=?",
                                 (parent['source_id'],parent['source_locator'])):
                evidence[ev['stream'],ev['line_no']]={'kind':ev['kind'],'record':json.loads(ev['payload'])}
        fields = raw['raw_fields']
        keep = ('email','email_source_type','email_verified_on_official_site','manual_found_email','manual_note',
                'manual_email_source_url','notes','status','validation_status','discovered_at','collected_at',
                'formatted_address','evidence_url','source_url','official_website','website')
        edits = [{'revision':r['revision'],'at':r['changed_at'],**json.loads(r['payload'])}
                 for r in db.execute('SELECT * FROM merchant_supplements WHERE record_id=? ORDER BY revision DESC', (record_id,))]
        items = list(evidence.values())
        return {'id':record_id,'fields':{key:fields[key] for key in keep if key in fields and fields[key] is not None},
                'sources':[{'path':json.loads(x['payload'])['path'],'locator':x['locator']} for x in refs],
                'evidence':items,'versions':edits}

    def save(self, value):
        keys = {'email','website','social','wecom','stage','notes','phone','verified'}
        if 'contact_name' in value:
            keys.add('contact_name')
        record_id, revision = value.get('id'), value.get('version')
        if (set(value) != keys | {'id','version'} or type(revision) is not int or
                not isinstance(record_id,str) or not re.fullmatch(r'observation:[0-9a-f]{64}',record_id)):
            raise ValueError('商家资料格式无效')
        fields = checked_fields(value, keys)
        with closing(self._archive(write=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM merchant_records WHERE record_id=?',(record_id,)).fetchone():
                raise ValueError('没有找到商家资料')
            prior = db.execute('SELECT coalesce(max(revision),0) FROM merchant_supplements WHERE record_id=?',(record_id,)).fetchone()[0]
            if prior != revision:
                raise ValueError('资料已更新，请重新打开后再保存')
            db.execute('INSERT INTO merchant_supplements VALUES(?,?,?,?)',
                       (record_id, revision+1, datetime.now(timezone.utc).isoformat(),json.dumps(fields,ensure_ascii=False)))
        return self.history_detail(record_id)


def checked_fields(value, keys):
    limits = {'email':254,'website':2048,'social':2048,'wecom':200,'stage':20,'notes':4000,'phone':100,'contact_name':200}
    fields = {}
    for key in keys - {'verified'}:
        if not isinstance(value[key], str) or len(value[key].strip()) > limits[key]:
            raise ValueError('联系资料格式或长度无效')
        fields[key] = value[key].strip()
    if type(value['verified']) is not bool:
        raise ValueError('人工核实状态无效')
    fields['verified'] = value['verified']
    if fields['email'] and not re.fullmatch(r'[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+', fields['email']):
        raise ValueError('请输入单个有效邮箱地址')
    if fields['website'] and (urlsplit(fields['website']).scheme not in ('http','https') or
                              not urlsplit(fields['website']).hostname or social_url(fields['website'])):
        raise ValueError('请输入独立官网，社交链接请填下方')
    if fields['social'] and not social_url(fields['social']):
        raise ValueError('请输入支持的社交媒体链接')
    if fields['stage'] not in ('未登记','待联系','跟进中','已结束'):
        raise ValueError('跟进状态无效')
    return fields


def classify(row):
    row = with_public_contact(row)
    item = row.get('enrichment') or {}
    state = item.get('state')
    has_email = bool(row.get('email'))
    validation = row.get('validation_status')
    social = bool(row.get('social') or social_url(row.get('website')))
    identity = validation in ('location_review','history_blocked') or state == 'identity_review'
    failed = state in ('network_error','dependency_unavailable','access_blocked')
    manual = (identity or not has_email and validation not in ('outside_active_city','rejected')
              and (social or validation == 'history_unverified' or
                   (failed and not item.get('retryable')) or state in ('no_public_email','not_found','complete')))
    return {**row,'manual':bool(manual),'identity_issue':identity,'social_only':social and not has_email
            and (not row.get('website') or social_url(row['website'])),'lookup_failed':failed}


def with_public_contact(row):
    """Project verified fields already saved with the task onto untouched contact fields."""
    item = row.get('enrichment') or {}
    result = item.get('result') or {}
    if (not isinstance(row.get('id'),int) or row.get('version') != 0
            or row.get('validation_status') in EXCLUDED or item.get('state') not in ('complete','no_public_email')
            or result.get('retained_verified_result') or result.get('confidence') != 'matched_public_business'
            or any(result.get(k,'') != (row.get(f) or '') for k,f in (
                ('matched_business_name','business_name'),('matched_city','city'),
                ('source_address','formatted_address'),('source_phone','phone')))):
        return row

    def host(value):
        try:
            url = urlsplit(text(value))
            if url.scheme in ('http','https') and url.hostname and not url.username and not url.password:
                return url.hostname.lower().removeprefix('www.')
        except ValueError:
            pass
        return ''

    website, email = result.get('website'), result.get('email')
    domain = host(website)
    existing_domain = host(row.get('website'))
    if not domain or (existing_domain and domain != existing_domain):
        return row
    proven = {e.get('field') for e in result.get('evidence',[]) if isinstance(e,dict)
              and e.get('value') == {'email':email,'website':website}.get(e.get('field'))
              and re.fullmatch(r'[0-9a-f]{64}',text(e.get('content_sha256'))) and host(e.get('url')) == domain}
    if 'website' not in proven:
        return row
    projected = {**row,'website':row.get('website') or website,'public_website_saved':True}
    if (not row.get('email') and item['state']=='complete' and 'email' in proven
            and re.fullmatch(r'[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+',text(email))):
        projected.update(email=email, public_email_saved=True)
    return projected


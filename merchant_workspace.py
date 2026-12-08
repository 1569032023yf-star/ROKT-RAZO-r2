
"""Shared merchant-list and historical evidence projection for the local workbench."""
from collections import defaultdict
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import re
import sqlite3
from urllib.parse import urlsplit

ARCHIVE_NAME = 'historical-archive.sqlite3'
SOCIAL_DOMAINS = ('facebook.com', 'instagram.com', 'linkedin.com', 'tiktok.com',
                  'youtube.com', 'pinterest.com', 'x.com', 'twitter.com')
EXCLUDED = ('outside_active_city', 'location_review', 'rejected', 'history_blocked')
OBSERVATION = re.compile(r'observation:[0-9a-f]{64}')
ARCHIVE_SNAPSHOT = ContextVar('merchant_archive_snapshot',default=None)


def archive_id(value):
    return isinstance(value, str) and OBSERVATION.fullmatch(value) is not None


def archived_contact_block(raw):
    return (any(raw.get(key) for key in ('unsubscribed_at','bounced_at','delivery_policy_review','contact_recovery_required'))
            or raw.get('review_status')=='rejected'
            or raw.get('status') in ('unsubscribed','bounced','review_rejected','delivery_issue')
            or raw.get('validation_status') in ('rejected','history_blocked'))


def archived_contacted(raw):
    return bool(raw.get('sent_at') or raw.get('replied_at') or raw.get('status') in ('sent','replied'))


def identity_key(row):
    name, city, state, address = (business_key(row[field]) for field in
                                 ('business_name', 'city', 'state', 'formatted_address'))
    if all(v and v not in ('unknown', '未知', '名称未记录') for v in (name, city, state, address)) and re.search(r'\d', address):
        return name, city, state, address
    return None


def identity_contacts(row):
    phone = re.sub(r'\D', '', text(row.get('phone')))
    phone = phone[-10:] if len(phone) == 10 or (len(phone) == 11 and phone.startswith('1')) else ''
    try:
        domain = (urlsplit(text(row.get('website'))).hostname or '').lower().removeprefix('www.')
    except ValueError:
        domain = ''
    return phone, domain if domain not in SOCIAL_DOMAINS and not social_url(row.get('website')) else ''


def corroborates(left, right):
    evidence = [(a, b) for a, b in zip(identity_contacts(left), identity_contacts(right)) if a and b]
    return bool(evidence) and all(a == b for a, b in evidence)


def identity_groups(live, historical, explicit=()):
    """Return archive versions grouped under an existing merchant or stable observation ID."""
    buckets = defaultdict(list)
    for row in (*live, *historical):
        key = identity_key(row)
        if key:
            buckets[key].append(row)
    owners = {row['id']: row['id'] for row in historical}
    ambiguous = set()
    for rows in buckets.values():
        versions = [row for row in rows if archive_id(row['id'])]
        current = [row for row in rows if type(row['id']) is int]
        if not versions or len(rows) == 1:
            continue
        if (len(current) <= 1 and not any(row['record_conflict'] for row in versions) and
                not (current and any(row['record_revision'] for row in versions)) and
                all(corroborates(a, b) for i, a in enumerate(rows) for b in rows[i+1:])):
            owner = current[0]['id'] if current else min(row['id'] for row in versions)
            owners.update((row['id'], owner) for row in versions)
        else:
            ambiguous.update(row['id'] for row in versions)
    records = {row['id']:row for row in historical}
    linked = defaultdict(set)
    for observation, discovery in explicit:
        source, destination = records.get(observation), records.get(discovery)
        if source and destination and observation != discovery:
            linked[observation].add(discovery)
    for observation, discovery_ids in linked.items():
        source = records[observation]
        targets = {owners[other] for other in discovery_ids}
        if len(targets) != 1:
            ambiguous.add(observation)
            continue
        target = records[min(discovery_ids)]
        location = identity_key(target)
        source_location = identity_key(source)
        matching_names = all(business_key(source[key]) == business_key(target[key])
                             for key in ('business_name','city','state'))
        conflicting_contact = any(a and b and a != b for a,b in zip(identity_contacts(source),identity_contacts(target)))
        if (location and matching_names and (not source_location or source_location == location)
                and not conflicting_contact and not discovery_ids.intersection(ambiguous)
                and not source['record_conflict'] and not target['record_conflict']
                and not (type(next(iter(targets))) is int and source['record_revision'])
                and observation not in ambiguous and owners[observation] in (observation, next(iter(targets)))):
            owners[observation] = next(iter(targets))
        else:
            ambiguous.add(observation)
    groups = defaultdict(list)
    for row in historical:
        groups[owners[row['id']]].append(row)
    return owners, groups, ambiguous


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

    def _versions(self, db):
        return db.execute("""
            SELECT m.*,s.payload supplement,s.revision FROM merchant_records m LEFT JOIN merchant_supplements s
                ON s.record_id=m.record_id AND s.revision=(SELECT max(revision) FROM merchant_supplements WHERE record_id=m.record_id)
            ORDER BY m.observed_at DESC,m.record_id
        """).fetchall()

    @staticmethod
    def _archive_history_states(db):
        fields = ('status','sent_at','replied_at','unsubscribed_at','bounced_at','delivery_policy_review',
                  'contact_recovery_required','review_status','validation_status')
        projection = ','.join(f"json_extract(payload,'$.raw_fields.{field}') AS [{field}]" for field in fields)
        return {row['record_id']:dict(row) for row in db.execute(f'SELECT record_id,{projection} FROM records')}

    @staticmethod
    def _recontact(row, history):
        return bool(row.get('email') and not row['identity_issue'] and
                    any(archived_contacted(raw) for raw in history) and
                    not any(archived_contact_block(raw) for raw in history))

    def _groups(self, db, archive, versions):
        live = [dict(row) for row in db.execute("""
            SELECT r.id,r.business_name,r.formatted_address,r.phone,r.website,q.city,q.state
            FROM lead_discovery_results r JOIN retail_city_queue q ON q.id=r.active_city_id
        """)]
        explicit = archive.execute("""
            SELECT lead.record_id, result.record_id FROM explicit_links e
            CROSS JOIN refs lead ON lead.source_id=e.source_id AND lead.locator=e.lead_locator
            CROSS JOIN refs result ON result.source_id=e.source_id AND result.locator=e.result_locator
        """)
        # Original identity evidence is independent of later edits to contact fields.
        originals = [self._historical({**row, 'supplement':None}) |
                     {'record_conflict':row['conflict'], 'record_revision':row['revision']} for row in versions]
        return identity_groups(live, originals, explicit)

    @contextmanager
    def archive_snapshot(self,live):
        if not self.archive.is_file():
            yield None
            return
        captured=ARCHIVE_SNAPSHOT.get()
        if captured and captured[:2]==(self,live):
            yield captured[2]
            return
        with closing(self._archive()) as archive:
            archive.execute('BEGIN')
            versions=self._versions(archive)
            owners,groups,ambiguous=self._groups(live,archive,versions)
            records={row['record_id']:row for row in versions}
            by_email,by_location=defaultdict(set),defaultdict(set)
            for key,version in records.items():
                extra=json.loads(version['supplement']) if version['supplement'] else {}
                for address in {version['email'].casefold(),text(extra.get('email')).casefold()}:
                    by_email[address].add(key)
                location=tuple(business_key(version[k]) for k in ('business_name','city','state'))
                by_location[location].add(key)
            snapshot=(archive,owners,groups,ambiguous,records,by_email,by_location)
            token=ARCHIVE_SNAPSHOT.set((self,live,snapshot))
            try:
                yield snapshot
            finally:
                ARCHIVE_SNAPSHOT.reset(token)

    def related_history(self, live, row, email):
        with self.archive_snapshot(live) as snapshot:
            if snapshot is None:
                return [], []
            archive,owners,groups,_,records,by_email,by_location=snapshot
            matched = []
            other = []
            location_name = tuple(business_key(row[k]) for k in ('business_name', 'city', 'state'))
            own={version['id'] for version in groups.get(row['id'],[])}
            ids=own | by_email.get(email,set()) | by_location.get(location_name,set())
            # Preserve the original version order for evaluation of competing evidence.
            for key in sorted(sorted(ids),key=lambda key:records[key]['observed_at'] or '',reverse=True):
                if owners[key] != row['id']:
                    other.append(key)
                    continue
                payload = archive.execute('SELECT payload FROM records WHERE record_id=?',(key,)).fetchone()[0]
                matched.append({**json.loads(payload)['raw_fields'],'archive_record_id':key})
        return matched, other

    def _archive_contact(self, owner, ids, records, ambiguous):
        versions = [records[row['id']] for row in ids]
        row = self._historical(records[owner])
        email = {text(v['email']).casefold() for v in versions if text(v['email'])}
        if owner not in ambiguous and not row['version'] and len(email) == 1:
            row['email'] = next(iter(email))
        row['identity_issue'] = (not identity_key(row) or owner in ambiguous or len(email) > 1
                                 or any(v['conflict'] or (v['revision'] and v['record_id'] != owner) for v in versions))
        if row['identity_issue']:
            row['validation_status'] = 'location_review'
        row['manual'] |= row['identity_issue']
        row['source_count'] = len(versions)
        return row

    def archive_contact(self, live, archive, merchant):
        captured=ARCHIVE_SNAPSHOT.get()
        if captured and captured[:2]==(self,live):
            _,owners,groups,ambiguous,records,*_=captured[2]
        else:
            versions=self._versions(archive)
            owners,groups,ambiguous=self._groups(live,archive,versions)
            records={r['record_id']:r for r in versions}
        owner = owners.get(merchant)
        if owner is None:
            raise ValueError('没有找到商家资料')
        if owner != merchant:
            raise ValueError('商家身份关联已更新，请刷新列表后选择合并后的商家')
        return self._archive_contact(owner, groups[owner], records, ambiguous)

    def archive_subject(self, merchant):
        if not self.archive.is_file():
            raise ValueError('商家的原始身份资料无法读取。')
        with closing(self.mail.connect()) as live, closing(self._archive()) as archive:
            row = self.archive_contact(live,archive,merchant)
        if row['identity_issue'] or not identity_contacts(row)[1]:
            raise ValueError('请先确认商家身份和已保存的官网。')
        return {key:row[key] for key in ('id','business_name','formatted_address','phone','city','state','website')}

    def list(self, items, runs):
        live_items = {i['merchant_id']: i for i in items}
        with closing(self.mail.connect()) as db:
            rows = [classify({**self.mail.contact(db, row['id']), 'state': row['state'], 'primary_type': row['primary_type'],
                     'enrichment': live_items.get(row['id'])})
                    for row in db.execute("SELECT r.id,q.state,r.primary_type FROM lead_discovery_results r JOIN retail_city_queue q ON q.id=r.active_city_id ORDER BY r.id DESC")]
            for row in rows:
                if row['validation_status'] == 'location_review' and self.source_review(row['id'],db=db)['resolved']:
                    row.update(classify({**row, 'validation_status':'email_extraction_pending'}))
            contacted = {r['id'] for r in db.execute("""
                SELECT m.id FROM lead_discovery_results m JOIN leads l ON l.id=m.linked_lead_id
                WHERE coalesce(l.bounced_at,'')='' AND coalesce(l.unsubscribed_at,'')=''
                  AND NOT EXISTS (SELECT 1 FROM suppression_list s WHERE lower(s.email)=lower(l.email))
                  AND EXISTS (SELECT 1 FROM send_log s WHERE s.lead_id=l.id AND s.status='sent')
                  AND NOT EXISTS (SELECT 1 FROM bounce_log b WHERE b.lead_id=l.id OR lower(b.email)=lower(l.email))
            """)}
            for row in rows:
                row['recontact_candidate'] = row['id'] in contacted and not row['identity_issue']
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
            with closing(self._archive()) as db, closing(self.mail.connect()) as live:
                versions = self._versions(db)
                records = {r['record_id']: r for r in versions}
                _, groups, ambiguous = self._groups(live, db, versions)
                states = self._archive_history_states(db)
                for owner, group in groups.items():
                    if archive_id(owner):
                        row = self._archive_contact(owner,group,records,ambiguous)
                        rows.append(classify({**row,'enrichment':live_items.get(owner)}))
                for row in rows:
                    archive_states = [states[version['id']] for version in groups.get(row['id'],[])]
                    row['recontact_candidate'] = self._recontact(row,archive_states) or (
                        row.get('recontact_candidate',False) and not any(map(archived_contact_block,archive_states)))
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
        return {'rows': rows, 'identity_review_count':sum(row['identity_issue'] for row in rows),
                'cities': sorted(cities.values(), key=lambda row: (row['state'],row['city'])),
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
        with closing(self._archive()) as db, closing(self.mail.connect()) as live:
            versions = self._versions(db)
            owners, groups, ambiguous = self._groups(live, db, versions)
            owner = owners.get(record_id, record_id)
            group = groups.get(owner, [])
            if type(record_id) is str and not group:
                raise ValueError('没有找到商家资料')
            if archive_id(owner):
                records = {r['record_id']: r for r in versions}
                result = self._archive_contact(owner, group, records, ambiguous)
            else:
                result = self.mail.get(owner)
            result['history'] = [self._evidence(db, row['id']) for row in group]
            if group:
                raw_history = [json.loads(db.execute('SELECT payload FROM records WHERE record_id=?',
                               (row['id'],)).fetchone()[0])['raw_fields'] for row in group]
                result['recontact_candidate'] = self._recontact(classify(result),raw_history)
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
        with closing(self.mail.connect()) as live, closing(self._archive(write=True)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self.archive_contact(live,db,record_id)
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
    if (not (type(row.get('id')) is int or archive_id(row.get('id')))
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
    saved = row.get('email')
    if type(row.get('id')) is int and row.get('version') != 0 and not (
            saved and existing_domain and text(saved).casefold() == text(email).casefold()):
        return row
    if not domain or (existing_domain and domain != existing_domain):
        return row
    proven = {e.get('field') for e in result.get('evidence',[]) if isinstance(e,dict)
              and e.get('value') == {'email':email,'website':website}.get(e.get('field'))
              and re.fullmatch(r'[0-9a-f]{64}',text(e.get('content_sha256'))) and host(e.get('url')) == domain}
    if 'website' not in proven:
        return row
    projected = {**row,'website':row.get('website') or website,'public_website_saved':True,
                 'verified_website':website}
    if ((not saved and row.get('version')==0 or saved and
         text(saved).casefold()==text(email).casefold()) and item['state']=='complete' and 'email' in proven
            and re.fullmatch(r'[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+',text(email))):
        projected.update(email=saved or email, public_email_saved=True)
    return projected


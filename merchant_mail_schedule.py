"""Persistent execution of explicitly confirmed dashboard email plans."""

from base64 import b64decode
from contextlib import closing
from datetime import datetime, timezone
from email.utils import make_msgid
import hashlib
from email.utils import parseaddr
import imaplib
import json
import re
import sqlite3
import ssl
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import bd_db
from discovery.discovery_service import DiscoveryService, _raw_payload
from discovery.normalizer import is_closed_status, is_suitable_retail
from broad_outreach_gate import BUSINESS_CATEGORIES, evaluate_broad_outreach
from email_hygiene import validate_contact_business_association
from history_crosscheck import cross_check, host, normalize_email
from mail_preview import TEMPLATE as EXAMPLE_TEMPLATE
from development.local_dashboard_v3_candidate import template_qa, templates
from inventory_source.mail_account import PROFILE
from inventory_source.outreach_control import NEW_OUTREACH_TARGET, MIN_SEND_DELAY_SECONDS, is_strict_a0
from merchant_mail_plans import TEST_MERCHANT, TEST_RECIPIENT, TEST_SENDER
import merchant_correspondence
from merchant_workspace import archive_id, archived_contact_block, archived_contacted, business_key, with_public_contact


GRACE_SECONDS = 15 * 60
INTERNAL_GRACE_SECONDS = 60
CLAIM_SECONDS = 180
MAILBOX_POLL_SECONDS = 300
VERSION = 'r2-mail-schedule-5'
ACCOUNT_DAILY_LIMIT = 20
ACCOUNT_SEND_ZONE = 'Asia/Taipei'
EDITABLE = ('scheduled','missed','cancelled','blocked','paused')
VERIFIED_MAPS_LEAD = 'r2_verified_maps_broad_ready'
VERIFIED_ARCHIVE_LEAD = 'r2_verified_archived_contact'
HISTORY_BLOCKS = ('previously_sent','hard_bounced','suppressed','unsubscribed','replied','rejected')
RECONTACT_SECONDS = 60 * 86400

STORE_TYPE_ALIASES = {
    'book store': 'bookstore', 'used book store': 'bookstore', 'used bookstore': 'bookstore',
    'souvenir store': 'gift shop', 'museum shop': 'museum gift shop',
}
MAP_RETAIL_TYPE_ALIASES = {'bookstore': 'book_store', 'gift shop': 'gift_shop'}


def normalized_outreach_type(value):
    label = ' '.join(str(value or '').casefold().replace('_', ' ').split())
    return STORE_TYPE_ALIASES.get(label, label)


def archived_maps_store_type(raw, contact):
    """Read a legacy Maps card's category field between its rating and street."""
    if raw.get('provider') != 'browser_maps':
        return ''
    try:
        source = urlsplit(raw.get('source_url') or '')
    except ValueError:
        return ''
    if source.scheme != 'https' or source.hostname not in ('www.google.com', 'google.com') or not source.path.startswith('/maps/place/'):
        return ''
    name = business_key(contact['business_name'])
    street = business_key(contact['formatted_address'].split(',')[0])
    if not re.match(r'^\d+[a-z]? ', street) or not name:
        return ''
    card = business_key(raw.get('primary_type') or raw.get('store_type')).replace('\ue934', '').strip()
    match = re.match(rf'^{re.escape(name)} {re.escape(name)} \d\.\d(?:\([\d,]+\))? (.+?)\s+{re.escape(street)}(?:\s|$)', card)
    category = normalized_outreach_type(match[1]) if match else ''
    return category if category in BUSINESS_CATEGORIES else ''


def now():
    return int(datetime.now(timezone.utc).timestamp())


def zone(name):
    if not isinstance(name,str) or '/' not in name or len(name)>80 or '..' in name:
        raise ValueError('请选择明确的地区时区，例如 America/Los_Angeles。')
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError('找不到地区时区，请核对名称或本机时区数据。') from None


def wall_time(value, name, fold):
    try:
        stamp = datetime.strptime(value,'%Y-%m-%dT%H:%M')
    except (ValueError, TypeError):
        raise ValueError('请选择有效的日期和时间。') from None
    if fold not in ('','0','1'):
        raise ValueError('请选择夏令时重复时段。')
    tz = zone(name)
    choices = []
    for option in (0,1):
        local = stamp.replace(tzinfo=tz,fold=option)
        utc = int(local.timestamp())
        if datetime.fromtimestamp(utc,tz).replace(tzinfo=None)==stamp and utc not in choices:
            choices.append(utc)
    if not choices:
        raise ValueError(f'{name} 的该时间因夏令时切换不存在，请选其他时间。')
    if len(choices)==2 and fold=='':
        raise ValueError(f'{name} 的该时间出现两次，请选择第一次或第二次。')
    return choices[int(fold)] if len(choices)==2 else choices[0]


def stamp(utc, name='Etc/UTC'):
    return datetime.fromtimestamp(utc,timezone.utc if name=='Etc/UTC' else zone(name)).isoformat(timespec='seconds')


def customer_attempts_on_account_day(db, timestamp):
    account=zone(ACCOUNT_SEND_ZONE)
    instant=datetime.fromtimestamp(timestamp,account)
    start=int(instant.replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
    return db.execute("""SELECT count(*) FROM dashboard_mail_dispatch
        WHERE lead_id IS NOT NULL AND attempted_at>=? AND attempted_at<=?""",(start,timestamp)).fetchone()[0]


def flags(db):
    return dict(db.execute('''SELECT key,value FROM system_config WHERE key IN
        ('send_pause','manual_pause','risk_gate_status','standing_authorization')'''))


def images_for(store, entry):
    images = []
    for asset_id in entry['asset_ids']:
        image = templates.asset(store,asset_id)
        images.append((asset_id,image['mime'],b64decode(image['data'],validate=True)))
    return images


class Schedule:
    def __init__(self, mail, settings, *, enrichment=None, workspace=None):
        self.mail = mail
        self.settings = settings
        self.enrichment = enrichment
        self.workspace = workspace
        self.heartbeat = None
        self.error = False
        self.outreach = None
        with closing(mail.connect()) as db, db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS dashboard_mail_schedules(
                    plan_id TEXT PRIMARY KEY, revision INTEGER NOT NULL, approval TEXT NOT NULL,
                    confirmed_at INTEGER NOT NULL, local_zone TEXT NOT NULL, options TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dashboard_mail_dispatch(
                    plan_id TEXT NOT NULL, position INTEGER NOT NULL, merchant TEXT NOT NULL,
                    lead_id INTEGER, recipient TEXT NOT NULL, snapshot TEXT NOT NULL,
                    zone TEXT, due INTEGER NOT NULL, approval TEXT NOT NULL,
                    status TEXT NOT NULL, reason TEXT NOT NULL DEFAULT '',
                    message_id TEXT UNIQUE, attempted_at INTEGER, smtp_code INTEGER,
                    sent_at INTEGER, server_message_id TEXT, mailbox_checked_at INTEGER,
                    PRIMARY KEY(plan_id,position));
                CREATE INDEX IF NOT EXISTS dashboard_mail_due ON dashboard_mail_dispatch(status,due);
                CREATE TABLE IF NOT EXISTS dashboard_mail_dispatch_overrides(
                    plan_id TEXT NOT NULL, position INTEGER NOT NULL, original_due INTEGER NOT NULL,
                    original_snapshot TEXT NOT NULL, authorized_due INTEGER NOT NULL,
                    authorized_at INTEGER NOT NULL, PRIMARY KEY(plan_id,position));
                CREATE TABLE IF NOT EXISTS dashboard_mail_control(id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL);
                INSERT OR IGNORE INTO dashboard_mail_control VALUES(1,0);
                CREATE TABLE IF NOT EXISTS dashboard_merchant_lead_links(
                    merchant_key TEXT PRIMARY KEY, lead_id INTEGER NOT NULL UNIQUE REFERENCES leads(id));
            ''')
            db.execute('BEGIN IMMEDIATE')
            columns = {column['name'] for column in db.execute('PRAGMA table_info(dashboard_mail_dispatch)')}
            if 'approval' not in columns:
                db.execute("ALTER TABLE dashboard_mail_dispatch ADD COLUMN approval TEXT NOT NULL DEFAULT ''")
                db.execute('''UPDATE dashboard_mail_dispatch SET approval=coalesce((SELECT approval
                              FROM dashboard_mail_schedules WHERE plan_id=dashboard_mail_dispatch.plan_id),'')''')
            if 'mailbox_checked_at' not in columns:
                db.execute('ALTER TABLE dashboard_mail_dispatch ADD COLUMN mailbox_checked_at INTEGER')

    def _gate_issues(self, db, internal, settings):
        issues=[]
        if db.execute('SELECT paused FROM dashboard_mail_control WHERE id=1').fetchone()[0]:
            issues.append(('mail-state','邮件发送已暂停'))
        policy = flags(db)
        if (policy.get('send_pause','false')!='false' or policy.get('manual_pause','false')!='false'
                or policy.get('risk_gate_status','clear')!='clear'):
            issues.append(('mail-state','原发信暂停或风险门禁仍在生效'))
        profile_keys = ('BD_SMTP_HOST','BD_SMTP_PORT','BD_SMTP_SSL','BD_SMTP_USER','BD_FROM_EMAIL')
        if any(settings.get(key)!=PROFILE[key] for key in profile_keys) or not settings.get('BD_SMTP_PASS'):
            issues.append(('mail-state','请检查本机企业邮箱发送配置'))
        if internal:
            if (settings.get('BD_TEST_MODE') not in ('true','false')
                    or settings.get('ROKT_INTERNAL_QA_ENABLED')!='true'
                    or settings.get('BD_TEST_EMAIL')!=TEST_RECIPIENT):
                issues.append(('mail-state','当前配置未允许向指定邮箱发送内部测试'))
        elif settings.get('BD_TEST_MODE')!='false' or policy.get('standing_authorization')!='true':
            issues.append(('mail-state','客户发送需要正式模式及现有正式发送授权'))
        return issues

    def _gate(self, db, internal, settings):
        issues=self._gate_issues(db,internal,settings)
        return issues[0][1] if issues else ''

    def _publication_issue(self, entry, scheduled):
        if scheduled or entry['merchant_id']==TEST_MERCHANT:
            return ''
        template=entry.get('template_id')
        if template==EXAMPLE_TEMPLATE:
            return '当前使用示例模板。请先发布正式模板，再生成新的计划预览。'
        if isinstance(template,str) and template.startswith('rokt-local-'):
            metadata=templates.read(self.mail.store,template)
            active=metadata['published']
            if metadata['archived']:
                return '此计划使用的模板已归档。请恢复模板，或用其他已发布模板重新生成计划。'
            if not active or active['version']!=entry.get('version'):
                return '此计划使用的模板尚未发布或已被替换。请发布要使用的模板，再生成计划预览。'
        return ''

    def diagnose(self, data):
        issues=[]
        def check(target, operation, merchant=None, group='配置'):
            try:
                return operation()
            except ValueError as error:
                issues.append({'target':target,'message':str(error),'merchant':merchant,'group':group})

        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN')
            saved=db.execute('SELECT entries FROM dashboard_mail_preview WHERE id=?',(data['id'],)).fetchone()
            if not saved:
                raise ValueError('找不到原邮件计划，请刷新已保存的计划。')
            states=dict(db.execute('SELECT position,status FROM dashboard_mail_dispatch WHERE plan_id=?',(data['id'],)))
            entries=[entry for pos,entry in enumerate(json.loads(saved['entries']))
                     if not states or states.get(pos) in EDITABLE]
            scheduled=bool(db.execute('SELECT 1 FROM dashboard_mail_schedules WHERE plan_id=?',(data['id'],)).fetchone())
            check('local-zone',lambda:zone(data['local_zone']))
            later=data['mode']=='later'
            if later and not data.get('when'):
                issues.append({'target':'when','message':'请选择发送日期和时间。','group':'时间'})
            emails, organizations=set(),set()
            for entry in entries:
                merchant=entry['merchant_id']
                recipient=entry['to']
                internal=merchant==TEST_MERCHANT
                target={'target':'merchant','merchant':merchant,'group':'商家','message':''}
                if not template_qa.MAILBOX.fullmatch(recipient) or recipient.casefold() in emails:
                    issues.append({**target,'message':entry['merchant']+' 的收件地址无效或在本批重复。'})
                emails.add(recipient.casefold())
                check('template-body',lambda:images_for(self.mail.store,entry),group='模板')
                lead=None
                if not internal:
                    publication=self._publication_issue(entry,scheduled)
                    if publication:
                        issues.append({'target':'template-publish','message':publication,'group':'模板'})
                    check('template-body',lambda:templates.require_customer_body(entry),group='模板')
                    db.execute('SAVEPOINT diagnosis')
                    try:
                        lead=check('merchant',lambda:self._customer(db,merchant,recipient,data['id'],link=True),
                                   merchant,group='商家')
                    finally:
                        db.execute('ROLLBACK TO diagnosis')
                        db.execute('RELEASE diagnosis')
                    if lead:
                        check('template-mailing-address',lambda:templates.require_customer_address(
                            self.mail.store,entry,templates.customer_region(lead)),group='模板')
                    organization=lead['organization_key'] if lead else ''
                    if organization and organization in organizations:
                        issues.append({**target,'message':entry['merchant']+' 所属机构在本批重复。'})
                    if organization:
                        organizations.add(organization)
                if later:
                    name=data['zones'].get(str(merchant)) or (lead['recipient_timezone']
                         if lead and lead['timezone_status']=='RESOLVED' else '')
                    if not name:
                        issues.append({'target':'recipient-zone','merchant':merchant,'group':'时间',
                                       'message':entry['merchant']+' 需要选择收件人的地区时区。'})
                    elif check('recipient-zone',lambda:zone(name),merchant,group='时间') and data.get('when'):
                        due=check('when',lambda:wall_time(data['when'],name,data['fold']),group='时间')
                        if due is not None and due<=now():
                            issues.append({'target':'when','message':'请选择尚未到达的发送时间。','group':'时间'})
            internal=bool(entries and entries[0]['merchant_id']==TEST_MERCHANT)
            issues.extend({'target':target,'message':message,'group':'发送权限'}
                          for target,message in self._gate_issues(db,internal,self.settings()))
        unique=[]
        for issue in issues:
            if issue not in unique:
                unique.append(issue)
        return {'issues':unique,'groups':['配置','时间','模板','商家','发送权限']}

    def _verified_candidate(self, db, merchant, recipient):
        if archive_id(merchant) and self.workspace is not None:
            return self._archive_candidate(db,merchant,recipient)
        if self.enrichment is None or type(merchant) is not int:
            raise ValueError('收件人尚未通过商家与正式发送线索的身份关联。')
        row = dict(db.execute('SELECT * FROM lead_discovery_results WHERE id=?',(merchant,)).fetchone() or ())
        raw = _raw_payload(row)
        if not isinstance(raw,dict):
            raise ValueError('原始地图回执无法核对。')
        store_type = normalized_outreach_type(row.get('primary_type'))
        discovery_type = MAP_RETAIL_TYPE_ALIASES.get(store_type, row.get('primary_type'))
        if (row.get('provider')!='browser_maps' or not row.get('provider_result_id') or row.get('country')!='US'
                or raw.get('source_url_verified') is not True or raw.get('city_match')!='matched'
                or not all(row.get(key) for key in ('city','state','formatted_address'))
                or is_closed_status(row.get('business_status'))
                or not is_suitable_retail(row['business_name'],discovery_type,raw.get('types') or [])[0]):
            raise ValueError('商家的地图身份或目标行业尚未通过核对。')
        contact = self.mail.contact(db,merchant)
        if (row['city'],row['state'])!=(contact['city'],contact['state']):
            raise ValueError('地图商家所在地与采集城市不一致。')
        if self.workspace is not None:
            source = self.workspace.source_review(merchant,db=db)
            if source['pairs'] and not source['resolved']:
                raise ValueError('此商家还有来源编号冲突待核实。')
            if source['resolved'] and contact['validation_status']=='location_review':
                contact['validation_status'] = row['validation_status']
        item = next(iter(self.enrichment.snapshot(merchant_id=merchant)['items']),{})
        fields = with_public_contact({**contact,'enrichment':item})
        email = normalize_email(recipient)
        result = item.get('result',{})
        checked_site = fields.get('verified_website') or fields['website']
        if not (email and normalize_email(fields.get('email'))==email and fields.get('public_email_saved')
                and fields.get('public_website_saved') and urlsplit(checked_site).scheme=='https'):
            raise ValueError('草稿收件人缺少与该商家一致的官网邮箱证据，请核对商家资料。')
        domain = host(checked_site)
        proof = [e for e in result.get('evidence',[]) if isinstance(e,dict)
                 and re.fullmatch('[0-9a-f]{64}',e.get('content_sha256') or '')
                 and urlsplit(e.get('url') or '').scheme=='https' and host(e.get('url'))==domain]
        city_proven = any(e.get('field')=='identity_city' and e.get('value')==row['city'] for e in proof)
        evidence = next((e for e in proof if e.get('field')=='email' and normalize_email(e.get('value'))==email
                         and email in {m.casefold() for m in template_qa.MAILBOX.findall(e.get('excerpt') or '')}),None)
        if not city_proven or evidence is None:
            raise ValueError('官网回执缺少该城市或原收件人的直接证据。')
        candidate = DiscoveryService._candidate_from_row({**row,'website':fields['website']},email=email,
            contact_form_url='',evidence_url=evidence['url'],evidence_snippet=evidence['excerpt'],
            evidence_method='official_page_visible',confidence_score='B',status='new',official_match=True)
        fit = evaluate_broad_outreach({'store_type':store_type,'store_name':candidate['store_name'],
            'email':email,'email_source_type':candidate['email_source_type']})
        if (not fit.broad_outreach_ready or fit.business_category not in BUSINESS_CATEGORIES
                or not validate_contact_business_association(candidate)[0]):
            raise ValueError('商家或官网邮箱未满足现有外联资格。')
        candidate['archive_aliases'] = [r['archive_record_id'] for r in self._check_archive_history(db,contact,email)]
        return candidate

    def _check_archive_history(self, db, contact, email):
        if self.workspace is None:
            return []
        versions, candidates = self.workspace.related_history(db,contact,email)
        if candidates:
            raise ValueError('有同邮箱或同名同城的记录尚未确认身份关联，请先核对。')
        if any(archived_contact_block(raw) for raw in versions):
            raise ValueError('该商家有退订、退信或其他禁止联系记录。')
        if any(map(archived_contacted,versions)):
            raise ValueError('该商家已有往来记录，可作为重新联系候选，本次首次联系计划未安排。')
        return versions

    def _archive_candidate(self, db, merchant, recipient):
        if not self.workspace.archive.is_file():
            raise ValueError('商家的原始身份资料无法读取。')
        with closing(self.workspace._archive()) as archive:
            contact = self.workspace.archive_contact(db,archive,merchant)
        if self.enrichment is not None:
            item = next(iter(self.enrichment.snapshot(merchant_id=merchant)['items']),{})
            contact = with_public_contact({**contact,'enrichment':item})
        email = normalize_email(recipient)
        if contact['identity_issue'] or not email or email != normalize_email(contact['email']):
            raise ValueError(contact['business_name']+' 的身份或收件邮箱需要核实。')
        versions = [(raw,False) for raw in self._check_archive_history(db,contact,email)]
        proof = (contact.get('enrichment') or {}).get('result',{}).get('evidence',[])
        checked_site = contact.get('verified_website') or contact['website']
        if contact.get('public_email_saved') and urlsplit(checked_site).scheme=='https':
            domain = host(checked_site)
            official = [e for e in proof if isinstance(e,dict) and re.fullmatch('[0-9a-f]{64}',e.get('content_sha256') or '')
                        and urlsplit(e.get('url') or '').scheme=='https' and host(e.get('url'))==domain]
            email_evidence = next((e for e in official if e.get('field')=='email' and normalize_email(e.get('value'))==email),None)
            checked_category = next((e['value'] for e in official if e.get('field')=='business_category'
                                     and e.get('value') in BUSINESS_CATEGORIES and e.get('excerpt')), None)
            if email_evidence and any(e.get('field')=='identity_city' and e.get('value')==contact['city'] for e in official):
                if not checked_category:
                    card_types = {archived_maps_store_type(raw, contact) for raw, _ in versions} - {''}
                    explicit_types = {normalized_outreach_type(raw.get('store_type') or raw.get('primary_type'))
                                      for raw, _ in versions} & BUSINESS_CATEGORIES
                    agreed_types = card_types | explicit_types
                    if len(agreed_types) == 1:
                        checked_category = agreed_types.pop()
                versions = [({**raw,'email_verified_on_official_site':True,'email':email,
                             'email_source_type':'official_page_visible','official_website':checked_site,
                             'store_type':checked_category or raw.get('store_type'),
                             'evidence_url':email_evidence['url'],'evidence_snippet':email_evidence.get('excerpt','')},
                             True) for raw,_ in versions]+versions
        for raw, rechecked_identity in versions:
            evidence_url = raw.get('evidence_url') or ''
            snippet = raw.get('evidence_snippet') or ''
            website = raw.get('official_website') or ''
            try:
                evidence_matches = (urlsplit(website).scheme == 'https' and urlsplit(evidence_url).scheme == 'https'
                                    and bool(host(website)) and host(website) == host(evidence_url)
                                    and host(website) == host(contact['website']))
            except ValueError:
                continue
            explicit_source = raw.get('email_source_type') in ('official_page_visible','official_mailto','wholesale_vendor_page')
            identity_in_excerpt = all(business_key(contact[field]) in business_key(snippet)
                                      for field in ('business_name','city'))
            if (raw.get('email_verified_on_official_site') not in (True,1) or not explicit_source
                    or not evidence_matches or not (is_strict_a0(raw) or identity_in_excerpt or rechecked_identity)
                    or normalize_email(raw.get('email')) != email
                    or raw.get('review_status') in ('identity_review','recheck_pending','rejected')
                    or raw.get('defer_reason')
                    or email not in {m.casefold() for m in template_qa.MAILBOX.findall(snippet)}
                    or is_closed_status(raw.get('business_status'))):
                continue
            store_type = normalized_outreach_type(raw.get('store_type'))
            candidate = DiscoveryService._candidate_from_row(
                {**contact, 'website':website, 'primary_type':store_type,
                 'raw_payload':{'store_type':store_type}},
                email=email, contact_form_url='', evidence_url=evidence_url, evidence_snippet=snippet,
                evidence_method=raw['email_source_type'], confidence_score='B', status='new', official_match=True)
            candidate.update(email_source_type=raw['email_source_type'])
            fit = evaluate_broad_outreach({**candidate,'email':email})
            if (fit.broad_outreach_ready and fit.business_category in BUSINESS_CATEGORIES
                    and validate_contact_business_association(candidate)[0]):
                return candidate
        raise ValueError(contact['business_name']+' 缺少同一商家身份、官网邮箱及发信资格的完整证据。')

    @staticmethod
    def _linked(db, merchant):
        if archive_id(merchant):
            row = db.execute('SELECT lead_id FROM dashboard_merchant_lead_links WHERE merchant_key=?',(merchant,)).fetchone()
        else:
            row = db.execute('''SELECT linked_lead_id FROM lead_discovery_results WHERE id=? AND validation_status NOT IN
                              ('rejected','outside_active_city','location_review','history_blocked')''',(merchant,)).fetchone()
        return row[0] if row else None

    def _link_customer(self, db, merchant, recipient):
        candidate = self._verified_candidate(db,merchant,recipient)
        history = cross_check(db,candidate)
        if any(history[key] for key in HISTORY_BLOCKS):
            raise ValueError('此商家或收件人有历史发送、回复、退信、退订或拒绝记录。')
        if history['result']=='new_candidate':
            lead_id = bd_db.insert_lead(candidate,conn=db)
            if not lead_id:
                raise ValueError('未能保存准确的正式发送线索，请核对可能的重复记录。')
            kind = VERIFIED_ARCHIVE_LEAD if archive_id(merchant) else VERIFIED_MAPS_LEAD
            db.execute('UPDATE leads SET send_eligibility=? WHERE id=?',(kind,lead_id))
        else:
            matches = history['related_leads']
            if (len(matches)!=1 or not all(matches[0][key] for key in ('same_location','same_business_identity','same_domain'))
                    or normalize_email(matches[0]['email'])!=candidate['email']):
                raise ValueError('正式线索存在身份、地址或收件人冲突，请先人工核对。')
            lead_id = matches[0]['id']
        if archive_id(merchant):
            if (db.execute('SELECT 1 FROM dashboard_merchant_lead_links WHERE lead_id=?',(lead_id,)).fetchone()
                    or db.execute('SELECT 1 FROM lead_discovery_results WHERE linked_lead_id=?',(lead_id,)).fetchone()):
                raise ValueError('正式线索已关联其他商家，请先核对两条商家身份。')
            db.execute('INSERT INTO dashboard_merchant_lead_links VALUES(?,?)',(merchant,lead_id))
        else:
            alias = db.execute('SELECT merchant_key FROM dashboard_merchant_lead_links WHERE lead_id=?',(lead_id,)).fetchone()
            if alias and alias[0] not in candidate.get('archive_aliases',[]):
                raise ValueError('正式线索已关联其他商家，请先核对两条商家身份。')
            db.execute('UPDATE lead_discovery_results SET linked_lead_id=? WHERE id=? AND linked_lead_id IS NULL',
                       (lead_id,merchant))
        return candidate

    def _customer(self, db, merchant, recipient, plan_id, *, link=False):
        linked = self._linked(db,merchant)
        candidate = self._link_customer(db,merchant,recipient) if link and linked is None else None
        lead = db.execute('SELECT * FROM leads WHERE id=? AND lower(email)=lower(?)',
                          (self._linked(db,merchant) if candidate else linked,recipient)).fetchone()
        if lead is None:
            raise ValueError('收件人尚未通过商家与正式发送线索的身份关联。')
        lead = dict(lead)
        ready = is_strict_a0(lead) or (lead['status']=='approved_manual_send' and lead['manual_verified_at']
                                      and lead['manual_email_source_url'])
        if (archive_id(merchant) or lead['send_eligibility'] in (VERIFIED_MAPS_LEAD,VERIFIED_ARCHIVE_LEAD)) and lead['status']=='new' and lead['review_status']=='pending':
            candidate = candidate or self._verified_candidate(db,merchant,recipient)
            other = cross_check(db,candidate,exclude_lead_id=lead['id'])
            ready = (not other['related_leads'] and not any(other[key] for key in HISTORY_BLOCKS if key!='previously_sent')
                     and all(lead[key]==candidate[key] for key in ('email','store_name','city','state',
                         'formatted_address','official_website','organization_key')))
        elif archive_id(merchant):
            self._verified_candidate(db,merchant,recipient)
        elif lead['send_eligibility']!=VERIFIED_MAPS_LEAD and self.workspace is not None:
            self._check_archive_history(db,self.mail.contact(db,merchant),normalize_email(recipient))
        if (not ready or lead['sent_at'] or lead['defer_reason']
                or lead['email_sendable']!=1 or lead['delivery_policy_review'] or lead['contact_recovery_required']
                or lead['unsubscribed_at'] or lead['bounced_at']):
            raise ValueError('此商家当前未达到正式发送资格。')
        if db.execute('''SELECT 1 FROM suppression_list WHERE lower(email)=lower(?)
                UNION ALL SELECT 1 FROM bounce_log WHERE lead_id=? OR lower(email)=lower(?)
                UNION ALL SELECT 1 FROM send_log WHERE (lead_id=? OR lower(email)=lower(?)) AND status='bounced'
                UNION ALL SELECT 1 FROM dashboard_mail_dispatch WHERE plan_id<>?
                    AND (lead_id=? OR lower(recipient)=lower(?) OR
                         (?<>'' AND lead_id IN (SELECT id FROM leads WHERE organization_key=?)))
                    AND status IN ('scheduled','sending','unknown')
                LIMIT 1''',(recipient,lead['id'],recipient,lead['id'],recipient,
                            plan_id,lead['id'],recipient,lead['organization_key'],lead['organization_key'])).fetchone():
            raise ValueError('此收件人有禁联、退信、结果不明或另一份待执行计划。')
        self._check_recontact(db,lead,recipient)
        return lead

    @staticmethod
    def _check_recontact(db, lead, recipient):
        scope = (lead['id'], recipient, lead['organization_key'], lead['organization_key'])
        cutoff = stamp(now()-RECONTACT_SECONDS)
        if db.execute('''SELECT 1 FROM send_log WHERE status='sent'
            AND (lead_id=? OR lower(email)=lower(?) OR
                 (?<>'' AND lead_id IN (SELECT id FROM leads WHERE organization_key=?)))
            AND (julianday(sent_at) IS NULL OR julianday(sent_at)>julianday(?)) LIMIT 1''',
            (*scope,cutoff)).fetchone():
            raise ValueError('距离最近一次成功发送未满 60 天，或发送时间无法确认。')
        if db.execute('''SELECT 1 FROM reply_log WHERE lead_id=? OR lower(email)=lower(?) OR
            (?<>'' AND lead_id IN (SELECT id FROM leads WHERE organization_key=?)) LIMIT 1''',scope).fetchone():
            raise ValueError('已有客户回复，请通过原有往来跟进。')
        if db.execute('''SELECT 1 FROM dashboard_mail_dispatch d WHERE d.status='accepted'
            AND (d.lead_id=? OR lower(d.recipient)=lower(?) OR
                 (?<>'' AND d.lead_id IN (SELECT id FROM leads WHERE organization_key=?)))
            AND NOT EXISTS (SELECT 1 FROM send_log s WHERE s.status='sent' AND s.message_id=d.message_id)
            LIMIT 1''',scope).fetchone():
            raise ValueError('已有发送回执尚未对账，暂不能再次联系。')
        if lead['organization_key'] and db.execute('''SELECT 1 FROM leads l
            WHERE l.organization_key=? AND l.organization_first_outreach_sent_at<>''
            AND (julianday(l.organization_first_outreach_sent_at) IS NULL
              OR julianday(l.organization_first_outreach_sent_at)>julianday(?)
              OR NOT EXISTS (SELECT 1 FROM send_log s WHERE s.status='sent'
                  AND s.lead_id=l.organization_first_outreach_lead_id))
            LIMIT 1''',(lead['organization_key'],cutoff)).fetchone():
            raise ValueError('同一机构近期已联系，或历史发送时间尚未对账。')

    def prepare(self, db, entries, plan_id, *, record_issue=None):
        if len(entries)>NEW_OUTREACH_TARGET:
            raise ValueError('超出单批邮件数量上限。')
        organizations = set()
        leads = set()
        for entry in entries:
            try:
                if entry['to'].casefold()==TEST_RECIPIENT.casefold():
                    raise ValueError('指定内部测试收件人须使用内部测试计划。')
                lead = self._customer(db,entry['merchant_id'],entry['to'],plan_id,link=True)
                organization = lead['organization_key']
                if lead['id'] in leads or (organization and organization in organizations):
                    raise ValueError('同一商家或机构在这批中只能安排一次。')
            except ValueError as error:
                if record_issue is None:
                    raise
                record_issue(ValueError(entry['merchant']+' · '+str(error)),entry['merchant_id'])
                continue
            leads.add(lead['id'])
            if organization:
                organizations.add(organization)

    def _review(self, db, data, clock, *, link=False):
        plan_id = data.get('id')
        if self.outreach and self.outreach._activity(db,plan_id):
            raise ValueError('此计划由发信活动管理，请在活动中操作。')
        if not isinstance(plan_id,str) or len(plan_id)>36 or data.get('mode') not in ('now','later'):
            raise ValueError('请选择有效的邮件计划和发送方式。')
        local_zone = data.get('local_zone')
        zone(local_zone)
        saved = db.execute('SELECT entries FROM dashboard_mail_preview WHERE id=?',(plan_id,)).fetchone()
        if not saved:
            raise ValueError('找不到原邮件计划。')
        previous = db.execute('SELECT * FROM dashboard_mail_schedules WHERE plan_id=?',(plan_id,)).fetchone()
        revision = previous['revision'] if previous else 0
        if type(data.get('revision')) is not int or data['revision']!=revision:
            raise ValueError('计划已改变，请刷新后重新核对。')
        old_states = dict(db.execute('SELECT position,status FROM dashboard_mail_dispatch WHERE plan_id=?',(plan_id,)))
        entries = [(position,entry) for position,entry in enumerate(json.loads(saved['entries']))
                   if not old_states or old_states.get(position) in EDITABLE]
        if not entries or len(entries)>NEW_OUTREACH_TARGET:
            raise ValueError('没有可安排的邮件，或超出单批邮件数量上限。')
        if 'sending' in old_states.values():
            raise ValueError('有邮件正在发送，请等待当前回执再修改。')
        selections = data.get('zones',{})
        if not isinstance(selections,dict):
            raise ValueError('请检查商家时区。')
        settings = self.settings()
        reviewed = []
        emails = set()
        organizations = set()
        for position, entry in entries:
            recipient = entry['to']
            merchant = entry['merchant_id']
            internal = merchant==TEST_MERCHANT
            if not template_qa.MAILBOX.fullmatch(recipient) or recipient.casefold() in emails:
                raise ValueError('计划包含无效或重复收件人。')
            emails.add(recipient.casefold())
            if internal and (recipient!=TEST_RECIPIENT or len(entries)!=1):
                raise ValueError('内部测试必须单独安排给指定收件人。')
            if not internal and recipient.casefold()==TEST_RECIPIENT.casefold():
                raise ValueError('指定内部测试收件人须使用内部测试计划。')
            if internal:
                with closing(templates._connect(self.mail.store)) as templates_db:
                    old = templates_db.execute('SELECT 1 FROM template_qa_runs WHERE template_version=? AND lower(recipient)=lower(?)',
                                               (entry['version'],recipient)).fetchone()
                if old:
                    raise ValueError('此内部模板版本已有发送回执。定时测试须另选已保存的模板版本。')
            else:
                templates.require_customer_body(entry)
            lead = None if internal else self._customer(db,merchant,recipient,plan_id,link=link)
            if lead:
                templates.require_customer_address(self.mail.store,entry,templates.customer_region(lead))
            organization = lead['organization_key'] if lead else ''
            if organization and organization in organizations:
                raise ValueError('同一机构在这批中有多个收件人，请保留一条。')
            if organization:
                organizations.add(organization)
            images_for(self.mail.store,entry)
            name = selections.get(str(merchant)) or (lead['recipient_timezone'] if lead and lead['timezone_status']=='RESOLVED' else '')
            if data['mode']=='later':
                if not name:
                    raise ValueError(entry['merchant']+' 的时区需要手动选择。')
                due = wall_time(data.get('when'),name,data.get('fold',''))
                if due<=clock:
                    raise ValueError(entry['merchant']+' 的发送时间已过。')
            else:
                due = clock
                if name:
                    zone(name)
            item = dict(position=position,entry=entry,lead_id=lead['id'] if lead else None,zone=name,due=due)
            reviewed.append(item)
        last_slot = None
        for item in sorted(reviewed,key=lambda item:item['due']):
            group_time = item['due']
            due = group_time if last_slot is None else max(group_time,last_slot+MIN_SEND_DELAY_SECONDS)
            item.update(due=due,local_time=stamp(due,local_zone),merchant_time=stamp(due,item['zone'] or 'Etc/UTC'),
                        group_time=stamp(group_time,item['zone'] or 'Etc/UTC'),group_local_time=stamp(group_time,local_zone))
            last_slot = due
        payload = json.dumps({'request':data,'entries':[(item['entry'],item['lead_id'],item['zone'],
                             item['due'] if data['mode']=='later' else None) for item in reviewed]},
                             sort_keys=True,separators=(',',':'),ensure_ascii=False)
        approval = hashlib.sha256(payload.encode()).hexdigest()
        gate = self._gate(db,reviewed[0]['lead_id'] is None,settings)
        if not gate:
            gate=next(filter(None,(self._publication_issue(item['entry'],previous is not None)
                                   for item in reviewed)), '')
        return reviewed,approval,gate

    def review(self, data):
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            entries,approval,gate = self._review(db,data,now(),link=True)
        return {'approval':approval,'gate':gate,'entries':[
            {'merchant':item['entry']['merchant'],'recipient':item['entry']['to'],'template':item['entry']['template'],
             'local_time':item['local_time'],'merchant_time':item['merchant_time'],'zone':item['zone'],
             'group_time':item['group_time'],'group_local_time':item['group_local_time']}
            for item in entries]}

    def confirm(self, data, approval):
        if not isinstance(approval,str) or len(approval)!=64:
            raise ValueError('需先核对这批收件人和发送时间。')
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            plan_id = data.get('id')
            old = db.execute('SELECT approval,revision FROM dashboard_mail_schedules WHERE plan_id=?',(plan_id,)).fetchone()
            if old and old['approval']==approval:
                return {'revision':old['revision'],'replayed':True}
            clock = now()
            entries,digest,gate = self._review(db,data,clock)
            if digest!=approval:
                raise ValueError('邮件或时间已改变，请重新核对。')
            if gate:
                raise ValueError(gate)
            revision = (old['revision'] if old else 0)+1
            db.execute('INSERT OR REPLACE INTO dashboard_mail_schedules VALUES(?,?,?,?,?,?)',
                       (plan_id,revision,digest,clock,data['local_zone'],json.dumps(data,ensure_ascii=False)))
            for item in entries:
                entry = item['entry']
                db.execute('''INSERT OR REPLACE INTO dashboard_mail_dispatch
                    (plan_id,position,merchant,lead_id,recipient,snapshot,zone,due,approval,status)
                    VALUES(?,?,?,?,?,?,?,?,?,'scheduled')''',
                    (plan_id,item['position'],str(entry['merchant_id']),item['lead_id'],entry['to'],
                     json.dumps(entry,ensure_ascii=False),item['zone'],item['due'],digest))
        return {'revision':revision,'replayed':False}

    def cancel(self, plan_id, revision):
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if self.outreach and self.outreach._activity(db,plan_id):
                raise ValueError('此计划由发信活动管理，请在活动中操作。')
            schedule = db.execute('SELECT revision FROM dashboard_mail_schedules WHERE plan_id=?',(plan_id,)).fetchone()
            if not schedule or schedule[0]!=revision:
                raise ValueError('计划版本已改变，请先刷新。')
            if db.execute("SELECT 1 FROM dashboard_mail_dispatch WHERE plan_id=? AND status IN ('sending','unknown')",(plan_id,)).fetchone():
                raise ValueError('还有正在投递或结果待核对的邮件。请先核对发送回执。')
            cancelled = db.execute('''UPDATE dashboard_mail_dispatch SET status='cancelled',reason=''
                WHERE plan_id=? AND status IN ('scheduled','missed')''',(plan_id,)).rowcount
            if cancelled:
                db.execute("UPDATE dashboard_mail_schedules SET revision=revision+1 WHERE plan_id=?",(plan_id,))
            return {'cancelled':cancelled}

    def delete_draft(self, plan_id):
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM dashboard_mail_schedules WHERE plan_id=?',(plan_id,)).fetchone():
                raise ValueError('已安排的邮件只能取消并归档。')
            if db.execute('SELECT 1 FROM dashboard_mail_dispatch WHERE plan_id=?',(plan_id,)).fetchone():
                raise ValueError('这份计划已有发送记录，无法删除。')
            if not db.execute('DELETE FROM dashboard_mail_preview WHERE id=?',(plan_id,)).rowcount:
                raise ValueError('找不到这份邮件草稿，请刷新。')
        return {'id':plan_id,'status':'deleted'}

    def control(self, paused):
        with closing(self.mail.connect()) as db, db:
            db.execute('UPDATE dashboard_mail_control SET paused=? WHERE id=1',(int(paused),))
        return self.status()

    def status(self):
        with closing(sqlite3.connect(self.mail.path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            paused = bool(db.execute('SELECT paused FROM dashboard_mail_control WHERE id=1').fetchone()[0])
            settings=self.settings()
            authorized=flags(db).get('standing_authorization')=='true'
            mode=settings.get('BD_TEST_MODE')=='false'
            gate=self._gate(db,False,settings)
        return {'version':VERSION,'paused':paused,'worker_running':self.heartbeat is not None
                and now()-self.heartbeat<CLAIM_SECONDS,'worker_error':self.error,'grace_minutes':GRACE_SECONDS//60,
                'customer_mode':mode,'customer_authorized':authorized,'customer_gate':gate,
                'company_mailing_address_configured':templates.mailing_address(self.mail.store)['configured'],
                'internal_grace_seconds':INTERNAL_GRACE_SECONDS}

    def attach(self, plans):
        with closing(self.mail.connect()) as db:
            batches = {row['plan_id']:dict(row) for row in db.execute('SELECT * FROM dashboard_mail_schedules')}
            active = {}
            for row in db.execute('SELECT * FROM dashboard_mail_dispatch ORDER BY position'):
                active.setdefault(row['plan_id'],[]).append(self._summary(row,batches[row['plan_id']]['local_zone']))
            for plan in plans:
                for entry in plan['entries']:
                    suggested = db.execute("SELECT recipient_timezone FROM leads WHERE id=? AND timezone_status='RESOLVED'",
                        (self._linked(db,entry['merchant_id']),)).fetchone()
                    entry['recipient_timezone'] = suggested[0] if suggested else ''
        for plan in plans:
            batch = batches.get(plan['id'])
            if batch:
                options = json.loads(batch['options'])
                plan['schedule'] = {'revision':batch['revision'],'options':options,'entries':active[plan['id']]}
        return plans

    @staticmethod
    def _summary(row, local_zone):
        return {**{key:row[key] for key in ('position','status','reason','smtp_code','message_id','zone')},
                'local_time':stamp(row['due'],local_zone),'merchant_time':stamp(row['due'],row['zone'] or 'Etc/UTC'),
                'sent_confirmed':bool(row['server_message_id'])}

    def _claim(self, settings, clock):
        with closing(sqlite3.connect(self.mail.path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            pending=db.execute("""SELECT 1 FROM dashboard_mail_dispatch
                WHERE (status='scheduled' AND due<=?) OR (status='sending' AND attempted_at<?) LIMIT 1""",
                (clock,clock-CLAIM_SECONDS)).fetchone()
        if not pending:
            return None
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute("""UPDATE dashboard_mail_dispatch SET status='missed',reason='已超过允许的发送延迟'
                          WHERE status='scheduled' AND
                            (due<? OR (lead_id IS NULL AND due<=?))""",
                       (clock-GRACE_SECONDS,clock-INTERNAL_GRACE_SECONDS))
            db.execute("""UPDATE dashboard_mail_dispatch SET status='unknown',reason='进程中断，需核对已发送'
                          WHERE status='sending' AND attempted_at<?""",(clock-CLAIM_SECONDS,))
            if db.execute('''SELECT 1 FROM dashboard_mail_dispatch WHERE status='sending' OR attempted_at>?''',
                          (clock-MIN_SEND_DELAY_SECONDS,)).fetchone():
                return None
            for row in db.execute("SELECT * FROM dashboard_mail_dispatch WHERE status='scheduled' AND due<=? ORDER BY due,plan_id,position",(clock,)).fetchall():
                gate = self._gate(db,row['lead_id'] is None,settings) or (
                    self.outreach.reason(db,row,clock,pause_risk=True) if self.outreach else '')
                if gate:
                    db.execute('UPDATE dashboard_mail_dispatch SET reason=? WHERE plan_id=? AND position=?',
                               (gate,row['plan_id'],row['position']))
                    continue
                if row['lead_id'] is not None:
                    if customer_attempts_on_account_day(db,clock)>=ACCOUNT_DAILY_LIMIT:
                        db.execute("UPDATE dashboard_mail_dispatch SET reason=? WHERE plan_id=? AND position=?",
                                   ('已达到全账户今日发送上限',row['plan_id'],row['position']))
                        continue
                    try:
                        if self.outreach and self.outreach._activity(db,row['plan_id']):
                            self.outreach._verify_frozen_contact(db,json.loads(row['snapshot']))
                        self._validate_customer(db,row,clock)
                    except ValueError as error:
                        db.execute("UPDATE dashboard_mail_dispatch SET status='blocked',reason=? WHERE plan_id=? AND position=?",
                                   (str(error),row['plan_id'],row['position']))
                        continue
                message_id = make_msgid(domain=TEST_SENDER.split('@')[1])
                db.execute("""UPDATE dashboard_mail_dispatch SET status='sending',reason='',message_id=?,attempted_at=?
                              WHERE plan_id=? AND position=?""",(message_id,clock,row['plan_id'],row['position']))
                return {**dict(row),'message_id':message_id}

    def _validate_customer(self, db, row, clock):
        entry = json.loads(row['snapshot'])
        templates.require_customer_body(entry)
        merchant = int(row['merchant']) if row['merchant'].isascii() and row['merchant'].isdigit() else row['merchant']
        lead = self._customer(db,merchant,row['recipient'],row['plan_id'])
        if row['lead_id']!=lead['id']:
            raise ValueError('商家与发送线索的关系已改变。')
        templates.require_customer_address(self.mail.store,entry,templates.customer_region(lead))
        since = stamp(clock-86400)
        accepted = db.execute('''SELECT count(*) FROM send_log WHERE status='sent' AND
             coalesce(message_type,'new_outreach')='new_outreach' AND julianday(sent_at)>=julianday(?)''',(since,)).fetchone()[0]
        unresolved = db.execute('''SELECT count(*) FROM dashboard_mail_dispatch
             WHERE status='unknown' AND lead_id IS NOT NULL AND attempted_at>=?''',(clock-86400,)).fetchone()[0]
        if accepted+unresolved>=NEW_OUTREACH_TARGET:
            raise ValueError('已达到正式邮件发送上限。')

    def tick(self):
        settings = self.settings()
        row = self._claim(settings,now())
        if not row:
            return
        entry = json.loads(row['snapshot'])
        outcome, code, reason = 'blocked',None,''
        def can_send():
            with closing(self.mail.connect()) as db:
                latest = db.execute('SELECT status FROM dashboard_mail_dispatch WHERE message_id=?',(row['message_id'],)).fetchone()
                current = now()
                expired = (current-row['due']>=INTERNAL_GRACE_SECONDS if row['lead_id'] is None
                           else current-row['due']>GRACE_SECONDS)
                if (not latest or latest['status']!='sending' or expired
                        or self._gate(db,row['lead_id'] is None,self.settings())):
                    return False
                if self.outreach and self.outreach.reason(db,row,current):
                    return False
                if row['lead_id'] is not None:
                    try:
                        if self.outreach and self.outreach._activity(db,row['plan_id']):
                            self.outreach._verify_frozen_contact(db,entry)
                        self._validate_customer(db,row,current)
                    except ValueError:
                        return False
                return True
        try:
            images = images_for(self.mail.store,entry)
            if can_send() and row['lead_id'] is None:
                result = template_qa.send_prepared(self.mail.store,self.mail.path,settings,row['recipient'],
                    entry,images,message_id=row['message_id'],allow_data=can_send,sent_at=stamp(now()))
                outcome, code = result['state'],result['smtp_code']
                if result['replayed']:
                    outcome, reason = 'blocked','此内部模板版本已经有发信回执'
            elif can_send():
                _, raw = templates.mime_message(entry,images,sender=settings['BD_FROM_EMAIL'],
                                               recipient=row['recipient'],message_id=row['message_id'],sent_at=stamp(now()))
                outcome, code = template_qa.deliver_smtp(settings,row['recipient'],raw,can_send)
            else:
                reason = '发送前门禁已改变，请核对'
        except ValueError as error:
            reason = str(error)
        self._finish(row['message_id'],outcome,code,reason)

    def _finish(self, message_id, outcome, code, reason='', server_id=None):
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM dashboard_mail_dispatch WHERE message_id=?',(message_id,)).fetchone()
            if not row or row['status'] not in ('sending','unknown','pending','accepted'):
                return
            at = now()
            if outcome=='accepted' and row['lead_id'] is not None and not db.execute(
                    'SELECT 1 FROM send_log WHERE message_id=? AND status=\'sent\'',(message_id,)).fetchone():
                entry = json.loads(row['snapshot'])
                db.execute('''INSERT INTO send_log (lead_id,email,subject,status,sent_at,message_id,template_id,batch_id,
                    message_type,recipient_timezone,scheduled_local_time,scheduled_utc_time,smtp_accepted_at,authorization_id)
                    VALUES(?,?,?,'sent',?,?,?,?,'new_outreach',?,?,?,?,?)''',
                    (row['lead_id'],row['recipient'],entry['subject'],stamp(at),message_id,entry['template'],row['plan_id'],
                     row['zone'],stamp(row['due'],row['zone'] or 'Etc/UTC'),stamp(row['due']),stamp(at) if code==250 else None,row['approval']))
                db.execute('''UPDATE leads SET organization_first_outreach_sent_at=?,organization_first_outreach_lead_id=?
                              WHERE id=? AND organization_key<>'' AND organization_first_outreach_sent_at='' ''',
                           (stamp(at),row['lead_id'],row['lead_id']))
            db.execute('''UPDATE dashboard_mail_dispatch SET status=?,smtp_code=coalesce(?,smtp_code),reason=?,
                          sent_at=coalesce(sent_at,?),server_message_id=coalesce(?,server_message_id)
                          WHERE message_id=?''',(outcome,code,reason,at if outcome=='accepted' else None,server_id,message_id))
            if self.outreach:
                self.outreach.on_result(db,row,outcome,code)

    def records(self, merchant):
        with closing(self.mail.connect()) as db:
            rows = db.execute('SELECT * FROM dashboard_mail_dispatch WHERE merchant=? OR lead_id=? ORDER BY due DESC',
                              (str(merchant),self._linked(db,merchant))).fetchall()
        messages = []
        for row in rows:
            entry = json.loads(row['snapshot'])
            messages.append({'id':'scheduled:'+str(row['message_id']),'message_id':row['message_id'],'message_id_count':1,
                         'email':row['recipient'],'subject':entry['subject'],'body':entry['body'],'template':entry['template'],
                         'sent_at':stamp(row['sent_at'] or row['attempted_at']) if row['attempted_at'] else '',
                         'scheduled_for':stamp(row['due'],row['zone'] or 'Etc/UTC'),'state':row['status'],'reason':row['reason'],
                         'smtp_code':row['smtp_code'],'server_message_id':row['server_message_id'],
                         'sent_confirmed':bool(row['server_message_id'])})
        return messages

    def correspondence(self, merchant, existing):
        messages = self.records(merchant)
        original_ids = {row['message_id'] for row in messages}
        history = merchant_correspondence.read(self.mail,merchant,messages)['messages']
        messages = [row for row in existing['messages'] if row['message_id'] not in original_ids]+history
        if any(row['replies'] for row in messages):
            status = '已收到回复'
        elif any(row.get('state','accepted')=='accepted' for row in messages):
            status = '已发送，等待回复'
        elif messages:
            status = '有邮件计划或待核对回执'
        else:
            status = existing['mail_status']
        return {'messages':messages,'mail_status':status,
                'can_sync':any(row.get('state','accepted') in ('accepted','unknown','pending') for row in messages)}

    def refresh(self, merchant, settings):
        records = [row for row in self.records(merchant) if row['state'] in ('unknown','pending','accepted')]
        if not records:
            return
        if (any(settings.get(key)!=PROFILE[key] for key in ('BD_IMAP_HOST','BD_IMAP_PORT','BD_IMAP_SSL','BD_IMAP_USER'))
                or not settings.get('BD_IMAP_PASS')):
            raise ValueError('企业邮箱 IMAP 尚未通过本机配置。')
        unchecked = [row for row in records if not row['server_message_id']]
        if unchecked:
            imap = None
            try:
                imap = imaplib.IMAP4_SSL(settings['BD_IMAP_HOST'],993,timeout=10,ssl_context=ssl.create_default_context())
                imap.login(settings['BD_IMAP_USER'],settings['BD_IMAP_PASS'])
                for row in unchecked:
                    for header in template_qa._matching_headers(imap,'"Sent Messages"','TO',row['email'],
                            'SINCE',merchant_correspondence._since(row['sent_at']),address=True):
                        actual = str(header['Message-ID'])
                        if ((actual==row['message_id'] or template_qa._tencent_alias(row['message_id'],actual))
                                and parseaddr(str(header['From']))[1].casefold()==TEST_SENDER.casefold()
                                and parseaddr(str(header['To']))[1].casefold()==row['email'].casefold()
                                and str(header['Subject'])==row['subject']):
                            self._finish(row['message_id'],'accepted',None,server_id=actual)
                            row['server_message_id'] = actual
                            row['state'] = 'accepted'
                            break
            except (OSError,imaplib.IMAP4.error) as error:
                raise ValueError('无法核对发件箱（'+type(error).__name__+'）。') from None
            finally:
                if imap is not None:
                    try:
                        imap.shutdown()
                    except OSError:
                        pass
        sent = [row for row in records if row['state']=='accepted']
        if sent:
            merchant_correspondence.refresh(self.mail,merchant,settings,sent)

    def work(self, stop):
        while not stop.is_set():
            self.heartbeat = now()
            try:
                self.tick()
                self.error = False
            except (OSError,ValueError,sqlite3.Error):
                self.error = True
            stop.wait(2)

    def watch_mailbox(self, stop):
        while not stop.wait(5):
            try:
                current = now()
                with closing(self.mail.connect()) as db, db:
                    db.execute('BEGIN IMMEDIATE')
                    candidate = db.execute('''SELECT merchant FROM dashboard_mail_dispatch
                        WHERE status IN ('accepted','unknown','pending') AND attempted_at>=?
                          AND coalesce(mailbox_checked_at,0)<?
                        ORDER BY mailbox_checked_at,attempted_at LIMIT 1''',
                        (current-30*86400,current-MAILBOX_POLL_SECONDS)).fetchone()
                    if candidate:
                        db.execute('UPDATE dashboard_mail_dispatch SET mailbox_checked_at=? WHERE merchant=?',
                                   (current,candidate['merchant']))
                if candidate:
                    self.refresh(candidate['merchant'],self.settings())
            except (OSError,ValueError,sqlite3.Error):
                # Keep the known receipt and display server check errors on manual sync.
                continue

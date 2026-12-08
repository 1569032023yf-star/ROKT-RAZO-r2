"""Bounded outreach activities over the existing merchant and mail scheduler."""
from collections import Counter
from contextlib import closing, contextmanager, nullcontext
from datetime import date, datetime, time, timedelta
import json
import re
import sqlite3
from urllib.parse import urlsplit
from uuid import UUID, uuid4, uuid5

from development.local_dashboard_v3_candidate import template_qa, templates
from inventory_source.timezone_resolver import RESOLVED, resolve_timezone
from merchant_mail_schedule import (ACCOUNT_DAILY_LIMIT, ACCOUNT_SEND_ZONE, MIN_SEND_DELAY_SECONDS, NEW_OUTREACH_TARGET, TEST_RECIPIENT,
                                    customer_attempts_on_account_day, images_for, normalized_outreach_type, now, stamp, wall_time, zone)
from merchant_workspace import EXCLUDED, archive_id
import merchant_correspondence


MAX_RECIPIENTS = 1000
SCAN_SECONDS = 600
SELECTION_LIFETIME = 24 * 3600
SCOPE_FIELDS = ('state', 'city', 'industry', 'name', 'email', 'filter', 'manual_only')
CONTACT_FILTERS = ('','email','missing','social','found','pending','unscheduled','lookup_failed',
                   'checked_missing','identity_review','recontact','manual')
CONTACT_IDENTITY = ('state','formatted_address','phone','website')
ACTIVE = ('active', 'paused')
VERIFIED_GENERAL_VERSION = 7
CATEGORY_NAMES = {
    'toy': {"toy store","game store","board game store","tabletop game store","card game store","puzzle store",
            "family game store","independent toy store","game and hobby store"},
    'book': {"book store","bookstore","independent bookstore","comic store","comic book store"},
    'gift': {"gift shop","independent gift store","souvenir store","tourist gift shop","local gift shop"},
    'museum': {"museum store","museum gift shop","visitor center store","visitor center gift shop",
               "museum shop","attraction gift shop"},
    'retail': {"general store","retail store","local specialty retailer","specialty retailer","independent retailer",
               "educational store","educational supply store","teacher supply store","children's store","hobby store"},
}
CATEGORY_BY_NAME={label:category for category,names in CATEGORY_NAMES.items() for label in names}
SCHEMA = '''
CREATE TABLE IF NOT EXISTS dashboard_outreach_selections(
    id TEXT PRIMARY KEY, created INTEGER NOT NULL, snapshot TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dashboard_outreach(
    id TEXT PRIMARY KEY, created INTEGER NOT NULL, status TEXT NOT NULL,
    rules TEXT NOT NULL, preview TEXT NOT NULL, next_scan INTEGER NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS dashboard_outreach_plans(
    plan_id TEXT PRIMARY KEY, activity_id TEXT NOT NULL REFERENCES dashboard_outreach(id));
CREATE INDEX IF NOT EXISTS dashboard_outreach_plan_group ON dashboard_outreach_plans(activity_id);
CREATE TABLE IF NOT EXISTS dashboard_outreach_followup(
    activity_id TEXT NOT NULL, merchant TEXT NOT NULL, reply_count INTEGER NOT NULL,
    PRIMARY KEY(activity_id,merchant));
'''


def scope(value):
    if (not isinstance(value,dict) or set(value)-set(SCOPE_FIELDS)
            or any(not isinstance(s,str) or len(s)>160 for s in value.values())):
        raise ValueError('请选择有效的商家范围。')
    result={key:value.get(key,'').strip().casefold() for key in SCOPE_FIELDS}
    if result['filter'] not in CONTACT_FILTERS or result['manual_only'] not in ('','1'):
        raise ValueError('请选择有效的资格或邮箱筛选条件。')
    return result


def matches(row, query):
    item = row.get('enrichment') or {}
    result = item.get('result',{})
    industry = [row.get('primary_type') or ''] + [e['value'] for e in result.get('evidence',[])
                                                  if e.get('field')=='business_category']
    for key in ('state','city'):
        if query[key] and (row.get(key) or '').strip().casefold()!=query[key]:
            return False
    current=query['filter']
    saved=bool(row.get('email'))
    state=item.get('state')
    if result.get('retained_verified_result') and state not in ('queued','running'):
        state=result.get('last_attempt',{}).get('state') or state
    found=not saved and bool(result.get('email')) and (state=='complete' or result.get('retained_verified_result'))
    contact={
        '':True,'email':saved,'missing':not saved and not row.get('identity_issue') and row.get('validation_status') not in EXCLUDED,
        'social':row.get('social_only'),'found':found,'pending':not saved and not found and state in ('queued','running'),
        'unscheduled':not saved and not item and row.get('validation_status') not in EXCLUDED,
        'lookup_failed':not saved and state in ('network_error','dependency_unavailable','access_blocked'),
        'checked_missing':not saved and not found and state in ('no_public_email','not_found'),
        'identity_review':row.get('identity_issue') or state=='identity_review','recontact':row.get('recontact_candidate'),
        'manual':row.get('manual'),
    }
    if not contact[current] or query['manual_only'] and not row.get('manual'):
        return False
    return (query['name'] in (row.get('business_name') or '').casefold()
            and query['email'] in (row.get('email') or '').casefold()
            and any(query['industry'] in label.casefold() for label in industry))


def merchant_category(row):
    def classify(value):
        return CATEGORY_BY_NAME.get(normalized_outreach_type(value))
    primary=classify(row.get('primary_type')) or classify(row.get('qualified_archive_type'))
    result=(row.get('enrichment') or {}).get('result') or {}
    def official_host(value):
        try:
            return (urlsplit(value).hostname or '').removeprefix('www.')
        except ValueError:
            return ''
    official=official_host(row.get('verified_website') or row.get('website') or '')
    evidence=set()
    for item in result.get('evidence',[]):
        if (item.get('field')!='business_category' or not item.get('excerpt')
                or not re.fullmatch('[0-9a-f]{64}',item.get('content_sha256') or '')):
            continue
        source=item.get('url') or ''
        if official and source.startswith('https://') and official_host(source)==official:
            evidence.add(classify(item.get('value')))
    evidence.discard(None)
    if primary=='retail' and len(evidence)==1:
        return next(iter(evidence))
    compatible=evidence-{'retail',primary}
    if primary and not compatible:
        return primary
    if primary=='gift' and compatible=={'museum'}:
        return 'museum'
    return next(iter(evidence)) if not primary and len(evidence)==1 else None


def allocate_categories(capacities, total, overrides):
    count=min(total,sum(capacities.values()))
    if overrides:
        if sum(overrides.values())>total:
            raise ValueError('各类型分配人数的总和不能超过本次联系目标。')
        return {key:min(capacity,overrides.get(key,0)) for key,capacity in capacities.items()}
    if not count:
        return dict.fromkeys(capacities,0)
    population=sum(capacities.values())
    portions={key:divmod(count*size,population) for key,size in capacities.items()}
    result={key:part[0] for key,part in portions.items()}
    for key in sorted(portions,key=lambda key:-portions[key][1])[:count-sum(result.values())]:
        result[key]+=1
    return result


def validate_rules(data, clock):
    shared={'scope','product','total','daily','start','end','local_time','account_zone','include_new'}
    segmented=isinstance(data,dict) and data.get('schema')==2
    fields={'schema','segments','allocation','mode'} if segmented else {'version'}
    if not isinstance(data,dict) or set(data)!=shared|fields:
        raise ValueError('请填写完整的活动规则。')
    if segmented:
        segments,allocation=data['segments'],data['allocation']
        if (data['mode'] not in ('auto','single') or not isinstance(segments,dict)
                or any(k not in templates.OUTREACH_TYPES or not isinstance(t,dict)
                       or not isinstance(t.get('id'),str) or type(t.get('version')) is not int or t['version']<=0
                       for k,t in segments.items())
                or not isinstance(allocation,dict)
                or any(k not in templates.OUTREACH_TYPES or type(v) is not int or v<0 for k,v in allocation.items())):
            raise ValueError('请检查模板匹配和各类型分配人数。')
    if (type(data['total']) is not int or not 1<=data['total']<=MAX_RECIPIENTS
            or type(data['daily']) is not int or not 1<=data['daily']<=NEW_OUTREACH_TARGET
            or (not segmented and (type(data['version']) is not int or data['version']<=0))
            or type(data['include_new']) is not bool
            or not isinstance(data['product'],str) or len(data['product'])>150 or set(data['product'])&{'\r','\n'}):
        raise ValueError('请核对人数、每日上限和模板版本。')
    zone(data['account_zone'])
    try:
        start,end = date.fromisoformat(data['start']),date.fromisoformat(data['end'])
        local = time.fromisoformat(data['local_time'])
        if (start>end or (end-start).days>365 or end<datetime.fromtimestamp(clock,zone(data['account_zone'])).date()
                or local.tzinfo or local.second or local.microsecond or not time(9)<=local<time(17)):
            raise ValueError
    except (TypeError,ValueError):
        raise ValueError('日期范围最多一年，发送起始时间请选择商家当地 09:00 至 17:00 前。') from None
    return {**data,'scope':scope(data['scope']),'start':start.isoformat(),'end':end.isoformat(),
            'local_time':local.isoformat(timespec='minutes'),'product':data['product'].strip()}


def slot(rules, merchant_zone, clock, reserved, counts, account_counts):
    """Keep each appointment inside the merchant's weekday window."""
    target, account = zone(merchant_zone),zone(rules['account_zone'])
    billing_zone=zone(ACCOUNT_SEND_ZONE)
    day = max(date.fromisoformat(rules['start']),datetime.fromtimestamp(clock,target).date())
    end = date.fromisoformat(rules['end'])
    while day<=end:
        if day.weekday()<5:
            begin = wall_time(f'{day}T{rules["local_time"]}',merchant_zone,'0')
            close = wall_time(f'{day}T17:00',merchant_zone,'0')
            due = max(begin,clock+120)
            for other in sorted(reserved):
                if due+MIN_SEND_DELAY_SECONDS<=other:
                    break
                if due<other+MIN_SEND_DELAY_SECONDS:
                    due=other+MIN_SEND_DELAY_SECONDS
            while due<close:
                account_day = datetime.fromtimestamp(due,account).date()
                billing_day=datetime.fromtimestamp(due,billing_zone).date()
                delays=[]
                if counts[account_day]>=rules['daily']:
                    delays.append(datetime.combine(account_day+timedelta(days=1),time(),account))
                if account_counts[billing_day]>=ACCOUNT_DAILY_LIMIT:
                    delays.append(datetime.combine(billing_day+timedelta(days=1),time(),billing_zone))
                if not delays:
                    return due,account_day,billing_day
                due=max(due+MIN_SEND_DELAY_SECONDS,*(int(midnight.timestamp()) for midnight in delays))
                for other in sorted(reserved):
                    if due+MIN_SEND_DELAY_SECONDS<=other:
                        break
                    if due<other+MIN_SEND_DELAY_SECONDS:
                        due=other+MIN_SEND_DELAY_SECONDS
        day+=timedelta(days=1)
    return None


class Outreach:
    def __init__(self, scheduler, rows):
        self.scheduler = scheduler
        self.mail = scheduler.mail
        self.rows = rows
        with closing(self.mail.connect()) as db, db:
            db.executescript(SCHEMA)

    def _lead(self, db, row, plan_id='qualification-only'):
        merchant, recipient = row['id'],row['email'].strip().casefold()
        if recipient==TEST_RECIPIENT.casefold() or not template_qa.MAILBOX.fullmatch(recipient):
            raise ValueError('缺少合格的业务邮箱。')
        return self.scheduler._customer(db,merchant,recipient,plan_id,link=True)

    def _archive_snapshot(self,db):
        workspace=self.scheduler.workspace
        return workspace.archive_snapshot(db) if workspace is not None else nullcontext()

    @contextmanager
    def _qualification_db(self):
        # Simulated links use a snapshot. Confirmation still checks live data.
        live_uri = self.mail.path.resolve().as_uri()+'?mode=ro'
        with closing(sqlite3.connect(':memory:',uri=True)) as db:
            with closing(sqlite3.connect(live_uri,uri=True)) as live:
                live.backup(db)
            db.row_factory = sqlite3.Row
            if self.mail.store is not None:
                retained = (self.mail.store/'retained_notes.sqlite3').resolve().as_uri()+'?mode=ro'
                db.execute('ATTACH DATABASE ? AS retained',(retained,))
            yield db

    def _candidates(self, query, excluded=()):
        results, rejected, examples = [],Counter(),[]
        def skip(row, reason):
            rejected[reason]+=1
            if len(examples)<20 and row.get('email'):
                examples.append({'id':row['id'],'merchant':row['business_name'],'reason':reason})
        seen_merchants,seen_email,seen_org = map(set,excluded or ((),(),()))
        rows = sorted(self.rows(),key=lambda row:(row['state'],row['city'],
                                                  row['business_name'].casefold(),str(row['id'])))
        with self._qualification_db() as db, self._archive_snapshot(db):
            for row in rows:
                if not matches(row,query) or str(row['id']) in seen_merchants:
                    continue
                email = (row.get('email') or '').strip().casefold()
                if email in seen_email:
                    skip(row,'同一邮箱已选入')
                    continue
                if row.get('identity_issue') or row.get('validation_status') in EXCLUDED:
                    skip(row,'身份、来源或经营范围待核实')
                    continue
                if not email:
                    skip(row,'缺少业务邮箱')
                    continue
                db.execute('SAVEPOINT outreach_check')
                try:
                    lead=self._lead(db,row)
                except ValueError as error:
                    skip(row,str(error).removeprefix(row['business_name']+' '))
                    continue
                finally:
                    db.execute('ROLLBACK TO outreach_check')
                    db.execute('RELEASE outreach_check')
                org=lead['organization_key']
                if org and org in seen_org:
                    skip(row,'同一机构已选入')
                    continue
                seen_merchants.add(str(row['id']))
                seen_email.add(email)
                if org:
                    seen_org.add(org)
                results.append({**row,'recipient':email,'organization':org,
                                'qualified_archive_type':lead['store_type'] if archive_id(row['id']) else '',
                                'lead_zone':lead['recipient_timezone']
                                if lead['timezone_status']==RESOLVED else ''})
        return results,dict(rejected),examples

    def selection(self, body):
        index,count = body.get('index',1),body.get('count',NEW_OUTREACH_TARGET)
        if type(index) is not int or type(count) is not int or index<1 or not 1<=count<=NEW_OUTREACH_TARGET:
            raise ValueError('请选择从第几家开始，每次最多选 40 家。')
        key=body.get('id')
        if key:
            with closing(self.mail.connect()) as db:
                old=db.execute('SELECT snapshot FROM dashboard_outreach_selections WHERE id=? AND created>=?',
                               (key,now()-SELECTION_LIFETIME)).fetchone()
            if not old:
                raise ValueError('筛选快照已过期，请重新获取。')
            snapshot=json.loads(old['snapshot'])
        else:
            query=scope(body.get('scope'))
            rows,rejected,examples=self._candidates(query)
            snapshot={'rows':[{k:row.get(k) for k in ('id','business_name','state','city','email',
                         'identity_issue','validation_status')} for row in rows],'rejected':rejected,'examples':examples}
            key=str(uuid4())
            with closing(self.mail.connect()) as db, db:
                db.execute('DELETE FROM dashboard_outreach_selections WHERE created<?',(now()-SELECTION_LIFETIME,))
                db.execute('INSERT INTO dashboard_outreach_selections VALUES(?,?,?)',
                           (key,now(),json.dumps(snapshot,ensure_ascii=False)))
        return {'id':key,'index':index,'total':len(snapshot['rows']),'rejected':snapshot['rejected'],
                'examples':snapshot.get('examples',[]),
                'rows':snapshot['rows'][index-1:index-1+count]}

    def _prepare(self, rules, clock, excluded=(), *, statistics=None):
        rows, skipped, _ = self._candidates(rules['scope'],excluded=excluded)
        results,rejected = [],Counter(skipped)
        segmented=rules.get('schema')==2
        counts=Counter()
        for row in rows:
            resolved,status = resolve_timezone(row['city'],row['state'])
            name=row['lead_zone'] or (resolved if status==RESOLVED else '')
            if not name:
                rejected['商家时区未确认']+=1
                continue
            zone(name)
            entry={'merchant_id':row['id'],'merchant':row['business_name'],'city':row['city'],
                   'to':row['recipient'],
                   'recipient_region':templates.customer_region(row),
                   'outreach_identity':{key:row.get(key) or '' for key in CONTACT_IDENTITY}}
            if segmented:
                category=merchant_category(row)
                if category is None:
                    rejected['商家类型待核实']+=1
                    continue
                counts[category]+=1
                entry['outreach_category']=category
                if category not in rules['segments']:
                    rejected['缺少已发布模板：'+templates.OUTREACH_TYPES[category]]+=1
                    continue
            results.append({'entry':entry,'zone':name,'organization':row['organization'],
                            'contact_name':row.get('contact_name') or ''})
        if segmented:
            if statistics is not None:
                statistics.update(counts)
            available=Counter(item['entry']['outreach_category'] for item in results)
            allocation=allocate_categories(available,rules['total'],rules['allocation'])
            chosen=[]
            for item in results:
                category=item['entry']['outreach_category']
                if allocation[category]:
                    chosen.append(item)
                    allocation[category]-=1
            return chosen,dict(rejected)
        return results,dict(rejected)

    def _freeze(self,rules,slots,*,allow_deleted=False):
        frozen=[]
        for item in slots:
            entry=item['entry']
            segment=rules['segments'][entry['outreach_category']] if rules.get('schema')==2 else None
            version=segment['version'] if segment else rules['version']
            snapshot,_=templates.render(self.mail.store,version,{'merchant_name':entry['merchant'],
                'contact_name':item['contact_name'],'product_name':rules['product']},allow_deleted=allow_deleted)
            if segment and snapshot['template_id']!=segment['id']:
                raise ValueError('模板关联已变化，请重新预览。')
            templates.require_customer_body(snapshot)
            snapshot=templates.freeze_customer_address(self.mail.store,snapshot,{'country':entry['recipient_region']})
            frozen.append({**item,'entry':{**snapshot,**entry,
                           'template':snapshot['template_id']+'@'+str(snapshot['version'])}})
        return frozen

    def _address_issues(self, slots):
        issues={}
        for item in slots:
            entry=item['entry']
            try:
                templates.require_customer_address(self.mail.store,entry,
                    entry.get('recipient_region') or templates.customer_region(entry.get('outreach_identity',{})))
            except ValueError as error:
                issues[str(error)]=None
        return list(issues)

    def _published_by_category(self, published):
        fallback = published.get(VERIFIED_GENERAL_VERSION)
        selected = {}
        for category in templates.OUTREACH_TYPES:
            options = [version for version, row in published.items() if category in row['types']]
            if options:
                selected[category] = max(options)
            elif fallback and fallback['template_id'] == templates.TEMPLATE_ID and not fallback['types']:
                selected[category] = VERIFIED_GENERAL_VERSION
        return selected

    def availability(self):
        clock=now()
        catalog=templates.catalog(self.mail.store)
        published=self._published_by_category(
            {row['published']['version']:row for row in catalog if row['published'] and not row['archived']})
        statistics={}
        self._prepare({'schema':2,'segments':published,'scope':scope({}),'total':0,'allocation':{}},
                      clock,statistics=statistics)
        return {'eligible':sum(statistics.values()),
                'available':sum(statistics.get(key,0) for key in published),'checked_at':clock}

    def review_categories(self, value):
        clock=now()
        if not isinstance(value,dict):
            raise ValueError('请检查人数、模板和发送时间。')
        permitted={'scope','total','start','local_time','mode','version','end','daily','allocation','product','include_new'}
        if set(value)-permitted:
            raise ValueError('含有无法识别的活动规则。')
        if type(value.get('total')) is not int or not 1<=value['total']<=MAX_RECIPIENTS:
            raise ValueError('请输入 1–1000 家的联系目标。')
        mode=value.get('mode','auto')
        catalog=templates.catalog(self.mail.store)
        published={row['published']['version']:row for row in catalog if row['published'] and not row['archived']}
        if mode=='single' and (type(value.get('version')) is not int or value['version'] not in published):
            raise ValueError('统一话术需要选择一份当前已发布的模板。')
        segments={}
        automatic=self._published_by_category(published) if mode=='auto' else {}
        for category in templates.OUTREACH_TYPES:
            version=value.get('version') if mode=='single' else automatic.get(category)
            if version is not None:
                segments[category]={'id':published[version]['template_id'],'version':version,'name':published[version]['name']}
        try:
            start=date.fromisoformat(value.get('start'))
        except (ValueError,TypeError):
            raise ValueError('请填写有效的开始日期。') from None
        day=value.get('daily',ACCOUNT_DAILY_LIMIT)
        if type(day) is not int or not 1<=day<=ACCOUNT_DAILY_LIMIT:
            raise ValueError('每日上限请选择 1–20 封。')
        end=value.get('end') or (start+timedelta(days=min(365,max(30,2*value['total']//day+14)))).isoformat()
        rules=validate_rules({'schema':2,'mode':mode,'segments':segments,'allocation':value.get('allocation',{}),
            'scope':value.get('scope',{}),'total':value['total'],'daily':day,'start':start.isoformat(),'end':end,
            'local_time':value.get('local_time','10:00'),'account_zone':ACCOUNT_SEND_ZONE,
            'product':value.get('product',''),'include_new':value.get('include_new',False)},clock)
        statistics={}
        items,skipped=self._prepare(rules,clock,statistics=statistics)
        key=str(uuid4())
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            appointments=self._freeze(rules,self._appointments(db,key,rules,items,clock))
            if len(appointments)<len(items):
                skipped['设定期限内没有可用发送时段']=len(items)-len(appointments)
            if appointments:
                snapshot={'items':appointments,'skipped':skipped,'eligible':sum(statistics.values()),'statistics':statistics}
                db.execute('INSERT INTO dashboard_outreach(id,created,status,rules,preview) VALUES(?,?,?,?,?)',
                           (key,clock,'draft',json.dumps(rules,ensure_ascii=False),json.dumps(snapshot,ensure_ascii=False)))
            gates=[message for _,message in self.scheduler._gate_issues(db,False,self.scheduler.settings())]
            gates.extend(self._address_issues(appointments))
        return self._category_preview(rules,key if appointments else None,statistics,appointments,skipped,gates)

    @staticmethod
    def _category_preview(rules,key,statistics,appointments,skipped,gates):
        samples={}
        entries=[]
        for item in appointments:
            entry=item['entry']
            category=entry['outreach_category']
            samples.setdefault(category,entry)
            entries.append({'merchant':entry['merchant'],'to':entry['to'],'category':category,
                            'when':stamp(item['due'],item['zone']),'account_when':stamp(item['due'],ACCOUNT_SEND_ZONE)})
        amounts=Counter(entry['category'] for entry in entries)
        return {'id':key,'eligible':sum(statistics.values()),'available':sum(statistics.get(k,0) for k in rules['segments']),
                'entries':entries,'skipped':skipped,'gate':gates[0] if gates else '',
                'gates':gates,'rules':rules,'batches':(len(entries)+39)//40,
                'categories':[{'key':k,'label':label,'eligible':statistics.get(k,0),'allocated':amounts[k],
                               'template':rules['segments'].get(k),'preview':samples.get(k)}
                              for k,label in templates.OUTREACH_TYPES.items()]}

    def review(self, data):
        clock=now()
        rules=validate_rules(data,clock)
        if not templates.published_version(self.mail.store,rules['version']):
            raise ValueError('请选择当前已发布的模板版本。')
        items,skipped=self._prepare(rules,clock)
        key=str(uuid4())
        if not items and not rules['include_new']:
            return {'id':None,'eligible':0,'entries':[],'skipped':skipped}
        with closing(self.mail.connect()) as db, db:
            appointments = self._freeze(rules,self._appointments(db,key,rules,items,clock))
            skipped['超出活动总量或期限内可排人数']=len(items)-len(appointments)
            snapshot = {'items':appointments,'skipped':skipped,'eligible':len(items)}
            db.execute("DELETE FROM dashboard_outreach WHERE status='draft' AND created<?",(clock-SELECTION_LIFETIME,))
            db.execute('INSERT INTO dashboard_outreach(id,created,status,rules,preview) VALUES(?,?,?,?,?)',
                       (key,clock,'draft',json.dumps(rules,ensure_ascii=False),json.dumps(snapshot,ensure_ascii=False)))
            gate=self.scheduler._gate(db,False,self.scheduler.settings()) or next(iter(self._address_issues(appointments)),'')
        return {'id':key,'eligible':len(items),'skipped':skipped,'gate':gate,'rules':rules,
                'entries':[{'merchant':i['entry']['merchant'],'to':i['entry']['to'],'zone':i['zone'],
                            'when':stamp(i['due'],i['zone']),'account_when':stamp(i['due'],rules['account_zone'])}
                           for i in appointments]}

    def _appointments(self, db, key, rules, items, clock):
        account=zone(rules['account_zone'])
        reserved=[row[0] for row in db.execute("SELECT due FROM dashboard_mail_dispatch WHERE status IN ('scheduled','sending')")]
        placed=[row[0] for row in db.execute('''SELECT d.due FROM dashboard_mail_dispatch d
            JOIN dashboard_outreach_plans p USING(plan_id) WHERE p.activity_id=?''',(key,))]
        counts=Counter(datetime.fromtimestamp(due,account).date() for due in placed)
        billing_zone=zone(ACCOUNT_SEND_ZONE)
        account_counts=Counter(datetime.fromtimestamp(row[0],billing_zone).date() for row in db.execute(
            "SELECT CASE WHEN attempted_at IS NULL THEN due ELSE attempted_at END FROM dashboard_mail_dispatch "
            "WHERE lead_id IS NOT NULL AND (status IN ('scheduled','sending') OR attempted_at IS NOT NULL)"))
        slots=[]
        remaining=max(0,rules['total']-len(placed))
        for item in items:
            if len(slots)>=remaining:
                break
            booking=slot(rules,item['zone'],clock,reserved,counts,account_counts)
            if booking:
                due,day,billing_day=booking
                reserved.append(due)
                counts[day]+=1
                account_counts[billing_day]+=1
                slots.append({**item,'due':due})
        return sorted(slots,key=lambda item:item['due'])

    def _schedule(self, db, key, rules, items, clock, *, reviewed=False, address_sha=None):
        with self._archive_snapshot(db):
            return self._schedule_entries(db,key,rules,items,clock,reviewed,address_sha)

    def _schedule_entries(self, db, key, rules, items, clock, reviewed, address_sha):
        slots=items if reviewed else self._freeze(rules,self._appointments(db,key,rules,items,clock),allow_deleted=True)
        batch_index=db.execute('SELECT count(*) FROM dashboard_outreach_plans WHERE activity_id=?',(key,)).fetchone()[0]
        added, skipped = 0,Counter()
        billing_zone=zone(ACCOUNT_SEND_ZONE)
        account_counts=Counter(datetime.fromtimestamp(row[0],billing_zone).date() for row in db.execute(
            "SELECT CASE WHEN attempted_at IS NULL THEN due ELSE attempted_at END FROM dashboard_mail_dispatch "
            "WHERE lead_id IS NOT NULL AND (status IN ('scheduled','sending') OR attempted_at IS NOT NULL)"))
        if len(slots)<len(items):
            skipped['剩余期限或总量没有可用时段']+=len(items)-len(slots)
        for offset in range(0,len(slots),NEW_OUTREACH_TARGET):
            plan_id=str(uuid5(UUID(key),str(batch_index)))
            entries=[]
            for item in slots[offset:offset+NEW_OUTREACH_TARGET]:
                entry=item['entry']
                billing_day=datetime.fromtimestamp(item['due'],billing_zone).date()
                if account_counts[billing_day]>=ACCOUNT_DAILY_LIMIT:
                    skipped['账户当天的发送名额已被占用，请重新预览']+=1
                    continue
                if item['due']<=clock or db.execute("""SELECT 1 FROM dashboard_mail_dispatch
                        WHERE status IN ('scheduled','sending') AND abs(due-?)<?""",
                        (item['due'],MIN_SEND_DELAY_SECONDS)).fetchone():
                    skipped['预览时段已过或已被占用，请重新核对安排']+=1
                    continue
                db.execute('SAVEPOINT activity_link')
                try:
                    templates.require_customer_body(entry)
                    lead=self._lead(db,{'id':entry['merchant_id'],'email':entry['to']},plan_id)
                    templates.require_customer_address(self.mail.store,entry,templates.customer_region(lead))
                    if address_sha is not None and entry.get('mailing_address_sha256')!=address_sha:
                        raise ValueError('活动确认后公司邮寄地址已改变，请重新核对活动。')
                    if lead['organization_key']!=item['organization']:
                        raise ValueError('商家机构关联已变化，请重新核对。')
                    self._verify_frozen_contact(db,entry)
                except ValueError as error:
                    db.execute('ROLLBACK TO activity_link')
                    skipped[str(error).removeprefix(entry['merchant']+' ')]+=1
                    continue
                finally:
                    db.execute('RELEASE activity_link')
                db.execute('''INSERT INTO dashboard_mail_dispatch
                    (plan_id,position,merchant,lead_id,recipient,snapshot,zone,due,approval,status)
                    VALUES(?,?,?,?,?,?,?,?,?,'scheduled')''',
                    (plan_id,len(entries),str(entry['merchant_id']),lead['id'],entry['to'],
                     json.dumps(entry,ensure_ascii=False),item['zone'],item['due'],key))
                account_counts[billing_day]+=1
                entries.append(entry)
            if entries:
                db.execute('INSERT INTO dashboard_outreach_plans VALUES(?,?)',(plan_id,key))
                db.execute('INSERT INTO dashboard_mail_preview(id,selection,entries) VALUES(?,?,?)',
                           (plan_id,json.dumps([e['merchant_id'] for e in entries]),json.dumps(entries,ensure_ascii=False)))
                db.execute('INSERT INTO dashboard_mail_schedules VALUES(?,1,?,?,?,?)',
                           (plan_id,key,clock,rules['account_zone'],json.dumps({'activity':key})))
                batch_index+=1
                added+=len(entries)
        return added,dict(skipped)

    def _verify_frozen_contact(self, db, entry):
        merchant=entry['merchant_id']
        workspace=self.scheduler.workspace
        if archive_id(merchant):
            with closing(workspace._archive()) as archive:
                current=workspace.archive_contact(db,archive,merchant)
        else:
            current=self.mail.contact(db,merchant)
            if (workspace and current['validation_status']=='location_review'
                    and workspace.source_review(merchant,db=db)['resolved']):
                current['validation_status']='email_extraction_pending'
        if self.scheduler.enrichment:
            from merchant_workspace import with_public_contact
            items=self.scheduler.enrichment.snapshot(merchant_id=merchant)['items']
            current=with_public_contact({**current,'enrichment':next(iter(items),None)})
        if (current['business_name']!=entry['merchant'] or current['city']!=entry['city']
                or current['email'].strip().casefold()!=entry['to']
                or any((current.get(key) or '')!=value for key,value in entry.get('outreach_identity',{}).items())):
            raise ValueError('商家身份资料或邮箱已变化，请重新核对。')

    def confirm(self, key):
        clock=now()
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute('SELECT * FROM dashboard_outreach WHERE id=?',(key,)).fetchone()
            if not row:
                raise ValueError('找不到待确认的活动。')
            if row['status']!='draft':
                return {'id':key,'replayed':True}
            if row['created']<clock-SELECTION_LIFETIME:
                raise ValueError('核对快照已过期，请重新核对。')
            rules=validate_rules(json.loads(row['rules']),clock)
            preview=json.loads(row['preview'])
            address_issues=self._address_issues(preview['items'])
            if address_issues:
                raise ValueError('；'.join(address_issues))
            if rules.get('schema')==2:
                gate=self.scheduler._gate(db,False,self.scheduler.settings())
                if gate:
                    raise ValueError(gate)
                if any(not templates.published_version(self.mail.store,version)
                       for version in {item['entry']['version'] for item in preview['items']}):
                    raise ValueError('有模板已归档或发布了新版本，请重新预览。')
            added,rejected=self._schedule(db,key,rules,preview['items'],clock,reviewed=True)
            if rules.get('schema')==2 and added!=len(preview['items']):
                raise ValueError('部分商家或发送时间已变化，请重新预览。'+'；'.join(rejected))
            counter=Counter(preview['skipped'])
            counter.update(rejected)
            db.execute("UPDATE dashboard_outreach SET status='active',preview=?,next_scan=? WHERE id=?",
                       (json.dumps({'eligible':preview['eligible'],'skipped':dict(counter)},ensure_ascii=False),
                        clock+SCAN_SECONDS,key))
        return {'id':key,'scheduled':added,'replayed':False,'skipped':rejected}

    def draft(self,key):
        with closing(self.mail.connect()) as db:
            row=db.execute("SELECT rules,preview FROM dashboard_outreach WHERE id=? AND status='draft'",(key,)).fetchone()
            if not row:
                raise ValueError('找不到此草稿，请刷新列表。')
            rules,snapshot=map(json.loads,row)
            if rules.get('schema')!=2:
                raise ValueError('旧版活动草稿可以删除后重新安排。')
            return self._category_preview(rules,key,snapshot['statistics'],snapshot['items'],snapshot['skipped'],
                                          [message for _,message in self.scheduler._gate_issues(db,False,self.scheduler.settings())]
                                          + self._address_issues(snapshot['items']))

    def control(self, key, action):
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if action=='delete-draft':
                if not db.execute("DELETE FROM dashboard_outreach WHERE id=? AND status='draft'",(key,)).rowcount:
                    raise ValueError('只能删除未确认的草稿。')
                return {'id':key,'status':'deleted'}
            target,required={'pause':('paused','active'),'resume':('active','paused'),
                             'cancel':('cancelled',None)}[action]
            if action=='resume' and self._risk(db,key,now()):
                raise ValueError('仍有未核对的发送结果，或近期退信、拒收过多。')
            if action=='cancel':
                states={row[0] for row in db.execute('''SELECT d.status FROM dashboard_mail_dispatch d
                    JOIN dashboard_outreach_plans p USING(plan_id) WHERE p.activity_id=?''',(key,))}
                if states & {'sending','unknown'}:
                    raise ValueError('还有正在投递或结果待核对的邮件。请先核对发送回执。')
                if 'accepted' in states:
                    target='stopped'
            result=db.execute("""UPDATE dashboard_outreach SET status=?,reason='' WHERE id=?
                AND status IN ('active','paused') AND (? IS NULL OR status=?)""",(target,key,required,required))
            if not result.rowcount:
                raise ValueError('当前活动状态无法执行此操作。')
            if action=='cancel':
                db.execute("""UPDATE dashboard_mail_dispatch SET status='cancelled',reason='用户取消活动'
                    WHERE plan_id IN (SELECT plan_id FROM dashboard_outreach_plans WHERE activity_id=?)
                    AND status IN ('scheduled','missed')""",(key,))
        return {'id':key,'status':target}

    def _activity(self,db,plan_id):
        return db.execute('''SELECT a.* FROM dashboard_outreach a JOIN dashboard_outreach_plans p
                             ON p.activity_id=a.id WHERE p.plan_id=?''',(plan_id,)).fetchone()

    def reissue_confirmed(self, activity_id, expected_count, first_due):
        """Revise an explicitly reauthorized, untouched activity without adding dispatch rows."""
        clock = now()
        if not 1 <= expected_count <= ACCOUNT_DAILY_LIMIT or first_due <= clock:
            raise ValueError('请确认本次名单数量和未来的发送时间。')
        last_due = first_due + (expected_count-1)*MIN_SEND_DELAY_SECONDS
        if stamp(first_due, ACCOUNT_SEND_ZONE)[:10] != stamp(last_due, ACCOUNT_SEND_ZONE)[:10]:
            raise ValueError('本次发送时间超出同一账户日期。')
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            activity = db.execute('SELECT * FROM dashboard_outreach WHERE id=?', (activity_id,)).fetchone()
            if not activity or activity['status'] != 'active' or self._risk(db, activity_id, clock):
                raise ValueError('活动不是可执行状态，或仍有风险暂停。')
            gate = self.scheduler._gate(db, False, self.scheduler.settings())
            if gate:
                raise ValueError(gate)
            rows = db.execute('''SELECT d.* FROM dashboard_mail_dispatch d
                JOIN dashboard_outreach_plans p USING(plan_id)
                WHERE p.activity_id=? ORDER BY d.due,d.plan_id,d.position''', (activity_id,)).fetchall()
            if (len(rows) != expected_count or len({r['merchant'] for r in rows}) != expected_count
                    or len({r['recipient'].casefold() for r in rows}) != expected_count
                    or any(r['status'] != 'scheduled' or r['lead_id'] is None
                           or r['attempted_at'] is not None or r['message_id'] is not None
                           or r['smtp_code'] is not None or r['server_message_id'] is not None for r in rows)):
                raise ValueError('名单或发送状态已经变化，必须先核对。')
            if db.execute('''SELECT 1 FROM dashboard_mail_dispatch d
                WHERE d.status IN ('scheduled','sending','unknown','pending') AND NOT EXISTS (
                    SELECT 1 FROM dashboard_outreach_plans p
                    WHERE p.plan_id=d.plan_id AND p.activity_id=?)''', (activity_id,)).fetchone():
                raise ValueError('还有其他待执行或结果未核对邮件，暂不能单独执行本批。')
            rules = json.loads(activity['rules'])
            # Do not let the earlier opt-in expand this once-only confirmation.
            rules['include_new'] = False
            revised = {}
            organizations = set()
            results = []
            for index, row in enumerate(rows):
                key, position = row['plan_id'], row['position']
                if key not in revised:
                    saved = db.execute('SELECT entries FROM dashboard_mail_preview WHERE id=?', (key,)).fetchone()
                    revised[key] = json.loads(saved['entries'])
                original = json.loads(row['snapshot'])
                if original != revised[key][position] or str(original['merchant_id']) != row['merchant'] or original['to'] != row['recipient']:
                    raise ValueError('发送快照和已保存计划没有对上，请先核对。')
                if original.get('mailing_address_sha256'):
                    raise ValueError('此计划已有邮寄地址快照，请先核对，避免重复安排。')
                due = first_due + index*MIN_SEND_DELAY_SECONDS
                db.execute('INSERT INTO dashboard_mail_dispatch_overrides VALUES(?,?,?,?,?,?)',
                           (key,position,row['due'],row['snapshot'],due,clock))
                reason = ''
                entry = original
                try:
                    lead = self.scheduler._customer(db, original['merchant_id'], row['recipient'], key)
                    org = lead['organization_key']
                    if org and org in organizations:
                        raise ValueError('此机构已在本批的另一封邮件中。')
                    if customer_attempts_on_account_day(db,due)+len([r for r in results if r['status']=='scheduled']) >= min(ACCOUNT_DAILY_LIMIT,rules['daily']):
                        raise ValueError('已达到账户或活动当天发送上限。')
                    clean = {**original, **{field:templates.LEGACY_MAILING_ADDRESS.sub('',original[field])
                                           for field in ('body','html')}}
                    entry = templates.freeze_customer_address(self.mail.store,clean,lead)
                    templates.require_customer_body(entry)
                    templates.require_published_snapshot(self.mail.store,entry)
                    candidate = {**dict(row),'snapshot':json.dumps(entry,ensure_ascii=False)}
                    self._verify_frozen_contact(db,entry)
                    self.scheduler._validate_customer(db,candidate,clock)
                    images_for(self.mail.store,entry)
                    if org:
                        organizations.add(org)
                except ValueError as error:
                    reason = str(error)
                status = 'blocked' if reason else 'scheduled'
                db.execute('UPDATE dashboard_mail_dispatch SET snapshot=?,due=?,status=?,reason=? WHERE plan_id=? AND position=?',
                           (json.dumps(entry,ensure_ascii=False),due,status,reason,key,position))
                revised[key][position] = entry
                results.append({'position':position,'plan_id':key,'status':status,'reason':reason,'due':due})
            for key, entries in revised.items():
                db.execute('UPDATE dashboard_mail_preview SET entries=? WHERE id=?',(json.dumps(entries,ensure_ascii=False),key))
                db.execute('UPDATE dashboard_mail_schedules SET revision=revision+1 WHERE plan_id=?',(key,))
            db.execute('UPDATE dashboard_outreach SET rules=? WHERE id=?',(json.dumps(rules,ensure_ascii=False),activity_id))
            return results

    def reason(self,db,row,clock,*,pause_risk=False):
        activity=self._activity(db,row['plan_id'])
        if not activity:
            return ''
        if activity['status']!='active':
            return '活动已暂停或取消'
        if self._risk(db,activity['id'],clock):
            message='活动风险暂停，请核查结果不明或退信'
            if pause_risk:
                db.execute("UPDATE dashboard_outreach SET status='paused',reason=? WHERE id=?",
                           (message,activity['id']))
            return message
        rules=json.loads(activity['rules'])
        one_time=db.execute('''SELECT 1 FROM dashboard_mail_dispatch_overrides
            WHERE plan_id=? AND position=? AND authorized_due=? AND authorized_due<=?''',
            (row['plan_id'],row['position'],row['due'],clock)).fetchone()
        if not one_time:
            local=datetime.fromtimestamp(clock,zone(row['zone']))
            if (local.weekday()>=5 or not rules['start']<=local.date().isoformat()<=rules['end']
                    or not time.fromisoformat(rules['local_time'])<=local.time()<time(17)):
                return '当前不在商家当地的核准发送时段'
        account=zone(rules['account_zone'])
        today=datetime.fromtimestamp(clock,account).date()
        bound=int(datetime.combine(today,time(),account).timestamp())
        sent=db.execute('''SELECT count(*) FROM dashboard_mail_dispatch d JOIN dashboard_outreach_plans p USING(plan_id)
            WHERE p.activity_id=? AND attempted_at>=? AND status IN ('accepted','unknown')''',
            (activity['id'],bound)).fetchone()[0]
        return '已达到本活动每日发送上限' if sent>=rules['daily'] else ''

    @staticmethod
    def _risk(db,key,clock):
        unknown=db.execute('''SELECT 1 FROM dashboard_mail_dispatch d JOIN dashboard_outreach_plans p USING(plan_id)
             WHERE p.activity_id=? AND d.status='unknown' LIMIT 1''',(key,)).fetchone()
        if unknown:
            return True
        accepted,bounces=db.execute('''SELECT count(*),coalesce(sum(EXISTS(
                SELECT 1 FROM bounce_log b WHERE (b.lead_id=d.lead_id OR lower(b.email)=lower(d.recipient))
                AND julianday(b.bounce_received_at)>=julianday(?, 'unixepoch'))),0)
            FROM dashboard_mail_dispatch d JOIN dashboard_outreach_plans p USING(plan_id)
            WHERE p.activity_id=? AND d.status='accepted' AND d.sent_at>=?''',(clock-30*86400,key,clock-30*86400)).fetchone()
        rejects=db.execute('''SELECT count(*) FROM dashboard_mail_dispatch d
            JOIN dashboard_outreach_plans p USING(plan_id)
            WHERE p.activity_id=? AND d.status='rejected' AND d.smtp_code BETWEEN 500 AND 599
                AND d.attempted_at>=?''',(key,clock-86400)).fetchone()[0]
        return (bounces>=3 and bounces*20>=accepted) or rejects>=3

    def on_result(self,db,row,outcome,code):
        activity=self._activity(db,row['plan_id'])
        if not activity or activity['status']!='active':
            return
        if outcome in ('unknown','connection_failed') or code and 400<=code<500:
            db.execute("UPDATE dashboard_outreach SET status='paused',reason=? WHERE id=?",
                       ('发送结果待核对' if outcome=='unknown' else '邮件服务受限或连接失败',activity['id']))
        elif self._risk(db,activity['id'],now()):
            db.execute("UPDATE dashboard_outreach SET status='paused',reason='近期退信或邮件服务器拒收过多' WHERE id=?",
                       (activity['id'],))

    def scan(self, clock):
        """Admit newly eligible merchants only within already confirmed rules."""
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('''UPDATE dashboard_outreach AS a SET status='completed'
              WHERE status='active' AND NOT EXISTS(
                SELECT 1 FROM dashboard_mail_dispatch d JOIN dashboard_outreach_plans p USING(plan_id)
                WHERE p.activity_id=a.id AND d.status IN ('scheduled','sending','unknown'))
              AND (json_extract(rules,'$.include_new')=0 OR json_extract(rules,'$.end')<?
                   OR json_extract(rules,'$.total')<=(SELECT count(*) FROM dashboard_mail_dispatch d
                     JOIN dashboard_outreach_plans p USING(plan_id) WHERE p.activity_id=a.id))''',
                ((datetime.fromtimestamp(clock,zone(ACCOUNT_SEND_ZONE)).date()-timedelta(days=1)).isoformat(),))
            active=db.execute("SELECT * FROM dashboard_outreach WHERE status='active' AND next_scan<=? ORDER BY next_scan",
                              (clock,)).fetchall()
            row=next((a for a in active if json.loads(a['rules'])['include_new']),None)
            if not row or self.scheduler._gate(db,False,self.scheduler.settings()):
                return
            key=row['id']
            rules=json.loads(row['rules'])
            if self._risk(db,key,clock):
                db.execute("UPDATE dashboard_outreach SET status='paused',reason='风险门禁暂停' WHERE id=?",(key,))
                return
            previous=db.execute('''SELECT d.merchant,d.recipient,l.organization_key,d.snapshot FROM dashboard_mail_dispatch d
                     JOIN dashboard_outreach_plans p USING(plan_id) LEFT JOIN leads l ON l.id=d.lead_id
                     WHERE p.activity_id=?''',(key,)).fetchall()
            db.execute('UPDATE dashboard_outreach SET next_scan=? WHERE id=?',(clock+SCAN_SECONDS,key))
        if not previous:
            return
        previous_entries=[{'entry':json.loads(item[3])} for item in previous]
        if self._address_issues(previous_entries):
            return
        address_sha=previous_entries[0]['entry']['mailing_address_sha256']
        if len(previous)>=rules['total'] or datetime.fromtimestamp(clock,zone(rules['account_zone'])).date()>date.fromisoformat(rules['end'])+timedelta(days=1):
            return
        excluded=tuple([r[i] for r in previous if r[i]] for i in range(3))
        if rules.get('schema')==2 and rules['allocation']:
            prior=Counter(json.loads(r[3]).get('outreach_category') for r in previous)
            rules['allocation']={k:max(0,count-prior[k]) for k,count in rules['allocation'].items()}
        items,_=self._prepare(rules,clock,excluded)
        with closing(self.mail.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            latest=db.execute('SELECT status FROM dashboard_outreach WHERE id=?',(key,)).fetchone()
            if latest['status']=='active' and not self.scheduler._gate(db,False,self.scheduler.settings()):
                self._schedule(db,key,rules,items,clock,address_sha=address_sha)

    def list(self):
        summary=[]
        with closing(self.mail.connect()) as db, closing(merchant_correspondence._store(self.mail)) as mailbox:
            for row in db.execute("SELECT * FROM dashboard_outreach ORDER BY created DESC"):
                key=row['id']
                rules=json.loads(row['rules'])
                preview=json.loads(row['preview'])
                messages=db.execute('''SELECT d.* FROM dashboard_mail_dispatch d JOIN dashboard_outreach_plans p USING(plan_id)
                    WHERE p.activity_id=? ORDER BY d.due''',(key,)).fetchall()
                counts=Counter(m['status'] for m in messages)
                next_due=next((m['due'] for m in messages if m['status']=='scheduled'),None)
                reasons=Counter(m['reason'] for m in messages if m['reason'] and m['status'] not in ('scheduled','sending'))
                reasons.update(preview['skipped'])
                replies, followup, followed = 0, [], []
                done=dict(db.execute('SELECT merchant,reply_count FROM dashboard_outreach_followup WHERE activity_id=?',(key,)))
                for message in messages:
                    if not message['message_id']:
                        continue
                    records=mailbox.execute('''SELECT reply_id,subject,received_at FROM merchant_mail_replies
                        WHERE original_message_id IN (?,?) ORDER BY received_at DESC''',
                        (message['message_id'],message['server_message_id'])).fetchall()
                    if records:
                        replies+=len(records)
                        merchant=message['merchant']
                        destination=followup if len(records)>done.get(merchant,0) else followed
                        destination.append({'id':merchant,'name':json.loads(message['snapshot'])['merchant'],
                                            'count':len(records),'subject':records[0]['subject']})
                summary.append({'id':key,'status':row['status'],'reason':row['reason'],'rules':rules,'counts':dict(counts),
                    'eligible':max(preview['eligible'],len(messages)),'total':len(messages),'replies':replies,
                    'batches':list(dict.fromkeys(message['plan_id'] for message in messages)),
                    'followup':followup,'followed':followed,'reasons':dict(reasons),
                    'next_due':stamp(next_due,rules['account_zone']) if next_due else None})
        return summary

    def followup(self,key,merchant,count):
        item=next((x for a in self.list() if a['id']==key for x in a['followup']
                   if x['id']==merchant and x['count']==count),None)
        if not item:
            raise ValueError('回复记录已变化，请刷新。')
        with closing(self.mail.connect()) as db, db:
            db.execute('INSERT OR REPLACE INTO dashboard_outreach_followup VALUES(?,?,?)',(key,merchant,count))
        return {'id':key}

    def work(self,stop):
        while not stop.wait(10):
            try:
                self.scan(now())
            except (ValueError,sqlite3.Error,OSError):
                stop.wait(30)

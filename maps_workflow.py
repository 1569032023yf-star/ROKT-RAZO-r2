"""Local Maps -> original Inventory staging -> public contact evidence workflow.

A bounded Maps round never changes an existing city's exhaustion/completion state.
No sending or promotion into the outreach leads table is performed here.
"""
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import json
import os
import sqlite3
import threading
import uuid
from urllib.parse import urlsplit

from inventory_tasks import places, bd_db
from discovery.discovery_service import DiscoveryService
from discovery.models import PlaceSearchResult
from discovery.normalizer import normalize_address, normalize_business_name, normalize_phone, is_suitable_retail, is_closed_status

SOURCE='browser_maps'
FINISH_REASON='map_round_saved_contacts_checked'
COVERAGE='公开地图有界检索：玩具店、书店、礼品店，每类最多前 5 家，去重后保存；本轮结束不代表全城搜尽。'
UPDATE_VERSION='20261207-r2-map-safe-continuation-1'
BATCH_FINISHED='本批已结束，等待选择下一批。\n'
STARTUP_PAUSE='地图队列已暂停；后续城市需明确授权后再恢复。\n'
TERMINAL_CONTACT_STATES={'complete','no_public_email','identity_review','not_found',
                         'access_blocked','network_error','dependency_unavailable'}


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


class MapsWorkflow:
    def __init__(self,tasks,enrichment,collector=None,max_results_per_query=5):
        self.tasks=tasks
        self.path=tasks.path
        self.enrichment=enrichment
        self.collector=collector or self._collect
        self.limit=max(1,min(20,int(max_results_per_query)))
        self.instance=str(uuid.uuid4())
        self.active_request_id=None
        self.worker_thread=None
        self.directory=self.path.parent.parent/'maps'
        self.directory.mkdir(parents=True,exist_ok=True)
        self.pause_file=self.directory/'queue-paused'
        self.batch_marker=self.directory/'batch-continuing'
        if self.batch_marker.exists():
            if not self.pause_file.exists():
                self.pause_file.write_text('上次连续运行被中断，等待用户继续。\n',encoding='utf-8')
            self.batch_marker.unlink()
        with closing(self._db()) as db, db:
            db.executescript('''CREATE TABLE IF NOT EXISTS dashboard_map_tasks(
                id TEXT PRIMARY KEY,place TEXT NOT NULL UNIQUE,city_id INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',phase TEXT NOT NULL DEFAULT 'queued',
                error TEXT NOT NULL DEFAULT '',coverage TEXT NOT NULL,contact_job TEXT,
                collector_json TEXT NOT NULL DEFAULT '{}',instance TEXT,updated_at TEXT NOT NULL,
                finished_at TEXT,attempts INTEGER NOT NULL DEFAULT 0,limit_per_query INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS dashboard_map_members(
                run_id TEXT NOT NULL,merchant_id INTEGER NOT NULL,source_url TEXT NOT NULL,
                website TEXT NOT NULL,result_json TEXT NOT NULL,validation_status TEXT NOT NULL,
                PRIMARY KEY(run_id,merchant_id));
                CREATE TABLE IF NOT EXISTS dashboard_map_batches(request_id TEXT PRIMARY KEY,selection TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dashboard_map_conflicts(
                run_id TEXT NOT NULL,provider_result_id TEXT NOT NULL,merchant_id INTEGER NOT NULL,
                result_json TEXT NOT NULL,reason TEXT NOT NULL,PRIMARY KEY(run_id,provider_result_id));
                CREATE TABLE IF NOT EXISTS dashboard_map_events(id INTEGER PRIMARY KEY,run_id TEXT NOT NULL,
                event_json TEXT NOT NULL,created_at TEXT NOT NULL);''')
            db.execute('BEGIN IMMEDIATE')
            if not self.pause_file.exists() and db.execute(
                    "SELECT 1 FROM dashboard_map_tasks WHERE status IN ('queued','running') LIMIT 1").fetchone():
                self.pause_file.write_text('重启后等待确认，已提交城市保持暂停。\n',encoding='utf-8')

    def _db(self):
        db=sqlite3.connect(self.path,timeout=15)
        db.row_factory=sqlite3.Row
        return db

    def _collect(self,city,state,*,run_id,observe):
        from maps_discovery import MapsDiscovery
        with closing(self._db()) as db, db:
            limit=db.execute('SELECT limit_per_query FROM dashboard_map_tasks WHERE id=?',(run_id,)).fetchone()[0]
        return MapsDiscovery(self.directory/run_id).collect_city(city,state,
            max_results_per_query=limit,observe=observe)

    def pause_queue(self):
        # The active city is allowed to finish; the next claim checks this marker.
        with closing(self._db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            self.pause_file.write_text('用户已暂停地图队列，当前城市结束后不再启动下一城。\n',encoding='utf-8')

    @staticmethod
    def _queue_head(db):
        return db.execute("""SELECT t.id,CASE WHEN t.status='queued' AND EXISTS(
                SELECT 1 FROM job_runs previous WHERE (previous.run_id=t.id OR previous.run_id GLOB t.id||':failed:*')
                AND previous.stage='inventory_maps' AND previous.status='failed')
                THEN 'interrupted' ELSE t.status END AS status,q.city FROM dashboard_map_tasks t
            JOIN retail_city_queue q ON q.id=t.city_id
            WHERE NOT(t.status='skipped' AND t.phase='deferred_user_review')
            AND NOT(t.status='finished' AND COALESCE(t.finished_at,'')<>'' AND EXISTS(
                SELECT 1 FROM job_runs j WHERE j.run_id=t.id AND j.stage='inventory_maps'
                AND j.status='stopped' AND COALESCE(j.finished_at,'')<>'' AND j.stop_reason=?))
            ORDER BY t.rowid LIMIT 1""",(FINISH_REASON,)).fetchone()

    def queue_head(self):
        with closing(self._db()) as db:
            row=self._queue_head(db)
            return dict(row) if row else None

    def resume_queue(self):
        # Unresolved cities can be set aside explicitly, never treated as finished.
        with closing(self._db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            task=self._queue_head(db)
            if db.execute("SELECT 1 FROM dashboard_map_tasks WHERE status='running'").fetchone():
                raise ValueError('当前城市仍在收尾，请等待后继续')
            if not task:raise ValueError('没有等待执行的地图城市')
            if task['status']!='queued':
                raise ValueError(task['city']+' 尚未正常结束，请先标记异常并跳过，或核查原任务')
            self.pause_file.unlink(missing_ok=True)

    @staticmethod
    def _batches(db):
        batches={}
        for batch in db.execute('SELECT request_id,selection FROM dashboard_map_batches'):
            try:
                selection=json.loads(batch['selection'])
                selected=selection['place_ids']
                identifier=uuid.UUID(batch['request_id'])
                for index,place in enumerate(selected):
                    key=batch['request_id'] if index==0 else str(uuid.uuid5(identifier,place))
                    batches[key]={'id':batch['request_id'],'position':index+1,'total':len(selected),
                                  'safe_skip':selection.get('safe_skip') is True}
            except (ValueError,KeyError,TypeError):
                continue
        return batches

    def _pause_at_batch_boundary(self,db,run_id):
        if self.pause_file.exists():return
        head=self._queue_head(db)
        batches=self._batches(db)
        batch=batches.get(run_id)
        next_batch=batches.get(head['id']) if head else None
        if not batch or not next_batch or next_batch['id']!=batch['id']:
            self.pause_file.write_text(BATCH_FINISHED,encoding='utf-8')

    def submit_batch(self,request_id,place_ids,limit_per_query=None,*,safe_skip=False):
        if not isinstance(request_id,str) or str(uuid.UUID(request_id))!=request_id:
            raise ValueError('请求编号无效')
        if not isinstance(place_ids,list) or not place_ids or len(place_ids)>100 or any(not isinstance(p,str) for p in place_ids) or len(set(place_ids))!=len(place_ids):
            raise ValueError('请选择 1–100 座不同的城市')
        selected=[places.unambiguous(p) for p in place_ids]
        limit=self.limit if limit_per_query is None else limit_per_query
        if type(limit) is not int or not 1<=limit<=20:raise ValueError('每类地图采集数量须为 1–20 的整数')
        if any(p['state']!='WA' for p in selected):
            raise ValueError('当前地图采集先开放华盛顿州城市')
        if type(safe_skip) is not bool:raise ValueError('请选择是否允许本批安全跳过')
        options={'place_ids':place_ids,'limit_per_query':limit}
        if safe_skip:options['safe_skip']=True
        selection=json.dumps(options)
        with closing(self._db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            previous=db.execute('SELECT selection FROM dashboard_map_batches WHERE request_id=?',(request_id,)).fetchone()
            if previous:
                if previous[0]!=selection: raise ValueError('该编号已用于另一组地图城市')
                return
            start_new=(self._queue_head(db) is None and self.pause_file.exists()
                       and self.pause_file.read_text(encoding='utf-8') in (BATCH_FINISHED,STARTUP_PAUSE))
            for index,p in enumerate(selected):
                if db.execute('SELECT 1 FROM dashboard_map_tasks WHERE place=?',(p['id'],)).fetchone():
                    raise ValueError(p['name']+' 已在地图任务或历史结果中')
                city=db.execute('SELECT id FROM retail_city_queue WHERE city=? AND state=?',(p['name'],p['state'])).fetchone()
                if city:
                    city_id=city['id']
                else:
                    city_id=db.execute("INSERT INTO retail_city_queue(city,state,priority,timezone,status) VALUES(?,?,?,'UTC','map_discovery_unverified')",(p['name'],p['state'],index+1)).lastrowid
                key=request_id if index==0 else str(uuid.uuid5(uuid.UUID(request_id),p['id']))
                if db.execute('SELECT 1 FROM job_runs WHERE run_id=?',(key,)).fetchone() or db.execute('SELECT 1 FROM preview_requests WHERE id=?',(key,)).fetchone():
                    raise ValueError('该请求编号已用于其他 Inventory 任务')
                db.execute('INSERT INTO dashboard_map_tasks(id,place,city_id,coverage,updated_at,limit_per_query) VALUES(?,?,?,?,?,?)',
                           (key,p['id'],city_id,COVERAGE.replace('5 家',str(limit)+' 家'),now(),limit))
            db.execute('INSERT INTO dashboard_map_batches VALUES(?,?)',(request_id,selection))
            if start_new:self.pause_file.unlink()

    def owns(self,run_id):
        with closing(self._db()) as db, db:return bool(db.execute('SELECT 1 FROM dashboard_map_tasks WHERE id=?',(run_id,)).fetchone())

    def _progress(self,run_id,event):
        # Telemetry failures cannot roll back a successfully saved business row.
        try:
            with closing(self._db()) as db, db:
                db.execute('INSERT INTO dashboard_map_events(run_id,event_json,created_at) VALUES(?,?,?)',(run_id,json.dumps(event,ensure_ascii=False),now()))
                db.execute('UPDATE dashboard_map_tasks SET updated_at=? WHERE id=?',(now(),run_id))
        except (sqlite3.Error,ValueError,TypeError):pass

    def _save_results(self,db,task,result):
        # Reuse original Inventory normalization and insert contract while keeping
        # pre-existing canonical records and their source payload byte-for-byte.
        service=DiscoveryService(db,provider_name='mock')
        ids=[];hints={}
        disputed=set()
        by_identity={}
        for raw in result.get('results',[]):
            from maps_discovery import canonical_place_url
            allowed=PlaceSearchResult.__dataclass_fields__
            value={k:v for k,v in raw.items() if k in allowed}
            value['provider']=SOURCE
            item=PlaceSearchResult(**value)
            source=urlsplit(item.source_url)
            metadata=item.raw_payload or {}
            single_panel=(metadata.get('source_url_kind')=='single_place_search_panel' and metadata.get('source_url_verified') is True and metadata.get('detail_status')=='ok')
            if not canonical_place_url(item.source_url,allow_single_search_panel=single_panel):
                raise ValueError('地图商家缺少真实 Google Maps 店铺来源')
            if not item.business_name or not item.provider_result_id:
                raise ValueError('地图商家缺少名称或稳定来源编号')
            existing=db.execute("SELECT id FROM lead_discovery_results WHERE provider=? AND provider_result_id=? ORDER BY id LIMIT 1",(SOURCE,item.provider_result_id)).fetchone()
            candidates=[]
            if not existing:
                if item.place_id:
                    candidates=db.execute('SELECT id,provider FROM lead_discovery_results WHERE place_id=? ORDER BY id',(item.place_id,)).fetchall()
                if not candidates and item.formatted_address and item.city and item.state:
                    candidates=db.execute("""SELECT id,provider FROM lead_discovery_results WHERE normalized_business_name=?
                        AND normalized_address=? AND lower(city)=lower(?) AND upper(state)=upper(?) ORDER BY id""",
                        (normalize_business_name(item.business_name),normalize_address(item.formatted_address),item.city,item.state)).fetchall()
                if not candidates and not item.formatted_address and normalize_phone(item.phone):
                    candidates=db.execute("""SELECT id,provider FROM lead_discovery_results WHERE normalized_business_name=?
                        AND normalized_phone=? AND city=? AND state=? ORDER BY id""",
                        (normalize_business_name(item.business_name),normalize_phone(item.phone),item.city,item.state)).fetchall()
                # Reuse an Inventory member without updating its canonical payload.
                if len(candidates)==1 and candidates[0]['provider']!=SOURCE:
                    existing=candidates[0]
            if existing:
                member=db.execute('SELECT result_json FROM dashboard_map_members WHERE run_id=? AND merchant_id=?',(task['id'],existing['id'])).fetchone()
                if member and json.loads(member['result_json']).get('provider_result_id')!=item.provider_result_id:
                    candidates=[existing]
                    existing=None
            if not existing and candidates:
                self._retain_conflict(db,task['id'],raw,[row['id'] for row in candidates])
                disputed.update(row['id'] for row in candidates)
                continue
            key=existing['id'] if existing else service._upsert_result(task['city_id'],raw.get('query_family') or item.primary_type or 'maps',item)[0]
            expected=places.unambiguous(task['place'])
            if metadata.get('detail_status') in ('parse_incomplete','network_error','access_blocked'):
                status='location_review'
            elif item.city.casefold()!=expected['name'].casefold() or item.state.upper()!=expected['state']:
                status='outside_active_city' if item.city and item.state else 'location_review'
            elif is_closed_status(item.business_status):status='rejected'
            else:
                suitable,_=is_suitable_retail(item.business_name,item.primary_type,item.types)
                status=('email_extraction_pending' if item.website else 'website_lookup_pending') if suitable else 'rejected'
            if not existing:
                db.execute('UPDATE lead_discovery_results SET validation_status=? WHERE id=?',(status,key))
            service._record_hit(key,raw.get('query_family') or item.primary_type or 'maps',item.source_query,SOURCE,item.provider_result_id)
            db.execute('INSERT OR REPLACE INTO dashboard_map_members VALUES(?,?,?,?,?,?)',
                       (task['id'],key,item.source_url,item.website,json.dumps(raw,ensure_ascii=False),status))
            identity=self._business_identity(raw)
            if identity:
                by_identity.setdefault(identity,{})[item.provider_result_id]=key
            if status not in ('outside_active_city','location_review','rejected'):
                ids.append(key)
                if item.website:hints[key]=[item.website]
        for ids_by_provider in by_identity.values():
            if len(ids_by_provider)>1:
                disputed.update(ids_by_provider.values())
        db.executemany("UPDATE dashboard_map_members SET validation_status='location_review' WHERE run_id=? AND merchant_id=?",
                       [(task['id'],merchant_id) for merchant_id in disputed])
        # Earlier failed captures may already have saved valid merchants. A
        # retry checks their contacts too, even if the new capture omits them.
        for row in db.execute("SELECT merchant_id,website FROM dashboard_map_members WHERE run_id=? AND validation_status NOT IN ('outside_active_city','location_review','rejected')",(task['id'],)):
            ids.append(row['merchant_id'])
            if row['website']:hints.setdefault(row['merchant_id'],[row['website']])
        eligible={row[0] for row in db.execute("SELECT merchant_id FROM dashboard_map_members WHERE run_id=? AND validation_status NOT IN ('outside_active_city','location_review','rejected')",(task['id'],))}
        return [i for i in dict.fromkeys(ids) if i in eligible],{k:v for k,v in hints.items() if k in eligible}

    @staticmethod
    def _review_only_query(result,query):
        """Accept only a returned, fully accounted-for query with identity gaps."""
        from maps_discovery import place_identity
        runs=[r for r in result.get('query_runs',[]) if r.get('query')==query.get('query') and r.get('query_family')==query.get('query_family')]
        if len(runs)!=1:return False
        r=runs[0]; raw=r.get('raw_observations',[]); found=r.get('results',[])
        n=r.get('list_candidates');limit=r.get('max_results'); terminal=r.get('terminal_evidence')
        if (query.get('status')!='partial' or query.get('error')!='DETAIL_IDENTITY_FIELDS_MISSING'
            or r.get('status')!='partial' or r.get('error')!='DETAIL_IDENTITY_FIELDS_MISSING'
            or query.get('stop_reason')!='detail_parse_incomplete' or r.get('stop_reason')!='detail_parse_incomplete'
            or r.get('navigation',{}).get('http_status')!=200 or type(n) is not int or n<=0
            or len(raw)!=n or len(found)!=n or query.get('results_count')!=n
            or not ((type(limit) is int and n>=limit) or terminal=='end_of_list')):
            return False
        missing=0; identities=[]
        for item in raw:
            if item.get('detail_navigation',{}).get('http_status')!=200:return False
            if item.get('detail_status')=='parse_incomplete' and item.get('detail_error')=='DETAIL_IDENTITY_FIELDS_MISSING':missing+=1
            elif item.get('detail_status')!='ok':return False
            identity=place_identity(item.get('maps_url',''))
            if not identity or not item.get('business_name'):return False
            identities.append(identity)
        return bool(missing and len(set(identities))==n and sorted(identities)==sorted(x.get('provider_result_id','') for x in found))

    @staticmethod
    def _retained_unresolved_query(result,query):
        """Allow individual unusable records only after an accounted-for response."""
        runs=[r for r in result.get('query_runs',[]) if r.get('query')==query.get('query') and r.get('query_family')==query.get('query_family')]
        if len(runs)!=1:return False
        run=runs[0];raw=run.get('raw_observations',[]);found=run.get('results',[]);rejected=run.get('rejected_records',[])
        errors=set(x.strip() for x in str(run.get('error','')).split(';') if x.strip())
        allowed={'MAPS_PLACE_URL_OR_NAME_MISSING','DETAIL_IDENTITY_FIELDS_MISSING'}
        n=run.get('list_candidates');limit=run.get('max_results')
        if (not errors or not errors<=allowed or query.get('error')!=run.get('error')
            or query.get('status')!='partial' or run.get('status')!='partial' or run.get('navigation',{}).get('http_status')!=200
            or type(n) is not int or n<=0 or len(raw)!=n or len(found)+len(rejected)!=n
            or query.get('results_count')!=len(found) or not rejected
            or not ((type(limit) is int and n>=limit) or run.get('terminal_evidence')=='end_of_list')):
            return False
        if any(x.get('detail_navigation',{}).get('http_status')!=200 for x in raw):return False
        if any(x.get('reason')!='MAPS_PLACE_URL_OR_NAME_MISSING' or x.get('raw_record') not in raw for x in rejected):return False
        return len({json.dumps(x['raw_record'],sort_keys=True,ensure_ascii=False) for x in rejected})==len(rejected)

    @staticmethod
    def _retain_conflict(db,run_id,result,merchant_ids):
        payload=json.dumps(result,ensure_ascii=False)
        key=result['provider_result_id']
        db.execute('INSERT OR IGNORE INTO dashboard_map_conflicts VALUES(?,?,?,?,?)',
                   (run_id,key,merchant_ids[0],payload,'来源编号不同，身份待核查'))
        saved=db.execute('SELECT result_json FROM dashboard_map_conflicts WHERE run_id=? AND provider_result_id=?',(run_id,key)).fetchone()
        if json.loads(saved[0])!=result:
            raise RuntimeError('同一来源编号已有不同的冲突回执，需核查')
        db.executemany("UPDATE dashboard_map_members SET validation_status='location_review' WHERE run_id=? AND merchant_id=?",
                       [(run_id,merchant_id) for merchant_id in merchant_ids])

    @staticmethod
    def _capture_categories(capture):
        failures=capture.get('errors') or capture.get('error')
        queries=capture.get('queries')
        if capture.get('status') not in ('ok','partial'):
            raise RuntimeError(str(failures or '地图返回状态未确认')[:700])
        if not isinstance(queries,list) or not queries or any(not isinstance(q,dict) or not q.get('query') or not q.get('query_family') for q in queries):
            raise RuntimeError('地图来源未给出本轮查询与截断证据')
        families={q['query_family'] for q in queries}
        requested=capture.get('requested_families')
        if (len(families)!=len(queries) or len({q['query'] for q in queries})!=len(queries)
            or len(capture.get('query_runs',[]))!=len(queries)
            or (requested is not None and (len(requested)!=len(queries) or set(requested)!=families
                or capture.get('executed_family_count')!=len(requested)))):
            raise RuntimeError('地图本轮检索类别回执缺失或重复')
        expected_errors=set()
        for q in queries:
            runs=[r for r in capture['query_runs'] if r.get('query')==q['query'] and r.get('query_family')==q['query_family']]
            if len(runs)!=1:raise RuntimeError('类别原始请求回执缺失或重复')
            run=runs[0]
            found=run.get('results',[])
            raw=run.get('raw_observations',[])
            candidates=run.get('list_candidates')
            reason=q.get('stop_reason')
            if (not q.get('snapshot_id') or q['snapshot_id']!=run.get('snapshot_id')
                or q.get('status')!=run.get('status') or run.get('status') not in ('ok','partial')
                or q.get('error','')!=run.get('error','')
                or q.get('terminal_evidence')!=run.get('terminal_evidence')
                or reason!=run.get('stop_reason',reason)
                or run.get('navigation',{}).get('http_status')!=200
                or type(candidates) is not int or candidates!=len(raw)
                or any(x.get('detail_navigation',{}).get('http_status')!=200 or x.get('detail_status') not in ('ok','parse_incomplete') for x in raw)):
                raise RuntimeError('类别请求是否完整返回尚未确认')
            keys=[item.get('provider_result_id') for item in found]
            if type(q.get('results_count')) is not int or len(keys)!=q['results_count'] or any(not k for k in keys) or len(set(keys))!=len(keys):
                raise RuntimeError('类别结果数量或来源编号未确认')
            rejected=MapsWorkflow._retained_unresolved_query(capture,q)
            review=rejected or MapsWorkflow._review_only_query(capture,q)
            error=q.get('error','')
            if len(found)+(len(run.get('rejected_records',[])) if rejected else 0)!=candidates:
                raise RuntimeError('类别候选记录尚未完全对账')
            if reason in ('end_of_list','no_results'):
                valid=run['terminal_evidence']==reason and (reason!='no_results' or not candidates)
            elif reason in ('result_limit','max_results'):
                valid=type(run.get('max_results')) is int and 0<run['max_results']<=candidates
            elif reason=='scroll_limit':
                valid=bool(candidates) and type(run.get('max_scrolls')) is int and run.get('scrolls',-1)>=run['max_scrolls']
            elif reason in ('single_place_coverage_unknown','unconfirmed'):
                valid=(run['terminal_evidence']=='single_place' and candidates==1 and raw[0]['detail_status']=='ok'
                       and raw[0].get('business_name')==found[0].get('business_name') and bool(found[0].get('source_url')))
            elif reason=='detail_parse_incomplete':
                valid=review
            elif reason in ('time_budget_limit','time_budget','budget_limit'):
                valid=bool(candidates) and error=='TIME_BUDGET_REACHED'
            else:
                valid=False
            if not valid or (error and not (review or reason in ('time_budget_limit','time_budget','budget_limit'))):
                raise RuntimeError(error or '类别停止原因或请求终态未确认')
            if error:expected_errors.add((q['query_family'],error))
            yield q,run,rejected
        if failures and (not isinstance(failures,list) or any(not isinstance(e,dict) for e in failures)
                         or {(e.get('query_family'),e.get('error')) for e in failures}!=expected_errors):
            raise RuntimeError(str(failures)[:700])

    @staticmethod
    def _validate_capture(capture):
        list(MapsWorkflow._capture_categories(capture))

    @staticmethod
    def _category_receipts(capture,members,conflicts=()):
        records=[(json.loads(m['result_json']),m) for m in members]
        records.extend((json.loads(c['result_json']),{'validation_status':'location_review'}) for c in conflicts)
        def saved_member(result):
            key=result.get('provider_result_id')
            exact=[m for raw,m in records if key and raw.get('provider_result_id')==key]
            return exact[0] if len(exact)==1 else None
        outcomes=[]
        for q,run,rejected in MapsWorkflow._capture_categories(capture):
            found=run['results']
            keys=[item['provider_result_id'] for item in found]
            matches=[saved_member(item) for item in found]
            if any(m is None for m in matches):
                raise RuntimeError('类别结果与已保存商家不一致')
            warnings=[]
            if rejected:
                warnings.extend({'provider_result_id':'','reason':x['reason']} for x in run.get('rejected_records',[]))
            for raw in run.get('raw_observations',[]):
                if raw.get('detail_status')=='parse_incomplete':
                    if rejected and any(x.get('raw_record')==raw for x in run.get('rejected_records',[])):
                        continue
                    from maps_discovery import place_identity
                    key=place_identity(raw.get('maps_url',''))
                    matched=[m for item,m in zip(found,matches) if item.get('provider_result_id')==key]
                    if len(matched)!=1 or matched[0]['validation_status'] not in ('location_review','rejected','outside_active_city'):
                        raise RuntimeError('资料不完整的商家尚未标记待核实')
                    warnings.append({'provider_result_id':key,'reason':raw.get('detail_error','')})
            outcomes.append({'query_family':q.get('query_family'),'request_status':q.get('status'),
                'stop_reason':q.get('stop_reason'),'terminal_evidence':q.get('terminal_evidence'),
                'coverage':'bounded_not_city_exhausted','returned':len(keys),'saved':len(keys),
                'exception':q.get('error',''),'review_records':warnings,'snapshot_id':q.get('snapshot_id')})
        return outcomes

    @staticmethod
    def _finished(db,run_id):
        return bool(db.execute("""SELECT 1 FROM dashboard_map_tasks t JOIN job_runs j ON j.run_id=t.id
            WHERE t.id=? AND t.status='finished' AND COALESCE(t.finished_at,'')<>''
            AND j.stage='inventory_maps' AND j.status='stopped' AND COALESCE(j.finished_at,'')<>''
            AND j.stop_reason=?""",(run_id,FINISH_REASON)).fetchone())

    def _fail(self,run_id,exc):
        with closing(self._db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if self._finished(db,run_id):return
            reason=str(exc)[:1000]
            closed=db.execute("""UPDATE job_runs SET status='failed',finished_at=CURRENT_TIMESTAMP,error=?
                WHERE run_id=? AND stage='inventory_maps' AND status='running'""",(reason,run_id)).rowcount
            db.execute("UPDATE dashboard_map_tasks SET status='failed',error=?,updated_at=? WHERE id=?",(reason,now(),run_id))
            batch=self._batches(db).get(run_id)
            if closed==1 and batch and batch['safe_skip'] and not self.pause_file.exists():
                task=db.execute('SELECT * FROM dashboard_map_tasks WHERE id=?',(run_id,)).fetchone()
                if self._auto_set_aside(db,task,finishing_here=True):return
            if not self.pause_file.exists():
                self.pause_file.write_text('本批遇到异常，等待用户处理。\n',encoding='utf-8')

    def _auto_set_aside(self,db,task,*,finishing_here=False):
        if not task or task['phase'] not in ('saving_results','contact_checks'):
            return False
        try:
            proof=self._partial_skip(db,task,json.loads(task['collector_json']),
                                     *self._isolation_receipts(db,task['id']),finishing_here=finishing_here)
        except (KeyError,TypeError,ValueError,RuntimeError,sqlite3.Error):
            return False
        if not proof['auto_allowed']:
            return False
        self._set_aside(db,task['id'],task['error'],'batch_approved_safe_skip',proof)
        if not finishing_here:
            self.pause_file.unlink(missing_ok=True)
        self._pause_at_batch_boundary(db,task['id'])
        return True

    @staticmethod
    def _set_aside(db,run_id,reason,action,proof=None):
        db.execute("UPDATE dashboard_map_tasks SET status='skipped',phase='deferred_user_review',error=?,updated_at=? WHERE id=?",(reason,now(),run_id))
        event={'phase':'deferred_user_review','reason':reason,'action':action}
        if proof:
            event['partial_receipt']=proof
        db.execute('INSERT INTO dashboard_map_events(run_id,event_json,created_at) VALUES(?,?,?)',(run_id,json.dumps(event,ensure_ascii=False),now()))

    @staticmethod
    def _check_saved_results(capture,members,conflicts):
        captured={item['provider_result_id']:item for item in capture['results']}
        observed={item['provider_result_id'] for run in capture['query_runs'] for item in run['results']}
        rows=[json.loads(row['result_json']) for row in [*members,*conflicts]]
        recorded={item['provider_result_id']:item for item in rows}
        if len(captured)!=len(capture['results']) or len(recorded)!=len(rows) or captured!=recorded or set(captured)!=observed:
            raise RuntimeError('类别结果与整城保存证据不一致')

    def _can_set_aside(self,db,task):
        try:
            capture=json.loads(task['collector_json'])
            members=db.execute('SELECT * FROM dashboard_map_members WHERE run_id=?',(task['id'],)).fetchall()
            conflicts=db.execute('SELECT * FROM dashboard_map_conflicts WHERE run_id=?',(task['id'],)).fetchall()
            outcomes=self._category_receipts(capture,members,conflicts)
            self._check_saved_results(capture,members,conflicts)
            finished={row[0] for row in db.execute("""SELECT json_extract(event_json,'$.snapshot_id')
                FROM dashboard_map_events WHERE run_id=? AND json_extract(event_json,'$.phase')='maps_query_finished'""",(task['id'],))}
            if any(outcome['snapshot_id'] not in finished for outcome in outcomes):return False
            return self._contacts_accounted_for(task,members)
        except (KeyError,ValueError,RuntimeError,sqlite3.Error):
            return False

    def _contacts_accounted_for(self,task,members):
        expected={r['merchant_id'] for r in members if r['validation_status'] not in ('outside_active_city','location_review','rejected')}
        if not task['contact_job']:
            return not expected
        try:
            snapshot=self.enrichment.snapshot(task['contact_job'])
            items=snapshot['items']
            return (len(items)==snapshot['total']==len(expected) and {i['merchant_id'] for i in items}==expected
                    and all(i['state'] in TERMINAL_CONTACT_STATES and not i.get('retryable') for i in items))
        except (KeyError,ValueError,RuntimeError,sqlite3.Error):
            return False

    @staticmethod
    def _isolation_receipts(db,run_id):
        events=[json.loads(row[0]) for row in db.execute(
            'SELECT event_json FROM dashboard_map_events WHERE run_id=? ORDER BY id',(run_id,))]
        receipts=db.execute("SELECT status,error,finished_at FROM job_runs WHERE stage='inventory_maps' AND (run_id=? OR run_id GLOB ?)",
                            (run_id,run_id+':failed:*')).fetchall()
        return events,receipts

    def _partial_skip(self,db,task,capture,events,receipts,*,finishing_here=False):
        """Separate a stopped request from a complete result, before accepting any partial save."""
        proof={'allowed':False,'auto_allowed':False,'kind':'unknown','gaps':[],'unfinished_merchants':[],
               'saved_count':0,'in_flight':None,
               'reason':'暂未核实原请求和部分保存结果。'}
        runs=capture.get('query_runs',[])
        if not runs:
            return proof
        queries=capture.get('queries',[])
        planned=capture.get('requested_families',[])
        observed=[q.get('query_family') for q in queries]
        observations=[(r,row) for r in runs for row in r.get('raw_observations',[])]
        platform=(capture.get('status')=='access_blocked' or any(
            r.get('status')=='access_blocked' or r.get('navigation',{}).get('http_status') in (403,429) for r in runs) or any(
            row.get('detail_status')=='access_blocked' or row.get('detail_navigation',{}).get('http_status') in (403,429)
            for _,row in observations))
        legacy_verification=any(row.get('detail_navigation',{}).get('http_status')==429
                                and row.get('detail_error')=='VERIFICATION_REQUIRED' for _,row in observations)
        if platform:
            kind='platform_restriction'
            if legacy_verification:proof['http_status']=429
        else:
            kind={'network_error':'network_error','partial':'incomplete_details',
                  'dependency_unavailable':'runtime_unavailable'}.get(capture.get('status'),'unknown')
        unconfirmed=[]
        for query,run in zip(queries,runs):
            try:
                self._validate_capture({'status':query.get('status'),'queries':[query],'query_runs':[run]})
            except (KeyError,TypeError,ValueError,RuntimeError):
                unconfirmed.append({'category':query.get('query_family'),'reason':'请求结果未完整确认'})
        proof.update(kind=kind,gaps=unconfirmed+[
                          {'category':name,'reason':'尚未开始'} for name in planned if name not in observed],
                     unfinished_merchants=[{'category':r.get('query_family'),'merchant':row.get('business_name') or '名称未确认',
                                            'reason':{'network_error':'商家详情读取超时或连接中断',
                                                      'access_blocked':'地图来源要求验证',
                                                      'parse_incomplete':'商家资料缺失'}.get(row.get('detail_status'),'详情未确认')}
                                           for r,row in observations if row.get('detail_status')!='ok']+
                                          [{'category':r.get('query_family'),
                                            'merchant':item.get('raw_record',{}).get('business_name') or '名称未确认',
                                            'reason':'缺少可核对的店铺名称或地图来源，原观察已保留'}
                                           for r in runs for item in r.get('rejected_records',[])])
        active=bool((self.active_request_id and not (finishing_here and self.active_request_id==task['id'])) or db.execute(
            "SELECT 1 FROM dashboard_map_tasks WHERE status='running'").fetchone()
            or any(row['status']=='running' for row in receipts))
        if active:
            return {**proof,'in_flight':True,'reason':'仍有地图请求或城市正在处理。'}
        if (task['status']!='failed' or task['phase'] not in ('saving_results','contact_checks')
                or not any(row['status']=='failed' and row['finished_at'] for row in receipts)
                or len(queries)!=len(runs) or not planned or planned[:len(queries)]!=observed
                or [run.get('query_family') for run in runs]!=observed
                or len(set(observed))!=len(observed)):
            return {**proof,'reason':'失败结束回执或已执行类别无法核实。'}
        for query,run in zip(queries,runs):
            snapshot=query.get('snapshot_id')
            sequence=[e for e in events if e.get('query_family')==query['query_family']
                      and e['phase'] in ('maps_query_started','maps_query_finished')]
            if (not snapshot or len(sequence)!=2 or sequence[0]['phase']!='maps_query_started'
                    or sequence[1]['phase']!='maps_query_finished'
                    or any(sequence[1].get(key)!=query.get(key) for key in
                           ('snapshot_id','status','terminal_evidence','results_count'))
                    or any(run.get(key)!=query.get(key) for key in ('snapshot_id','status','terminal_evidence'))
                    or len(run.get('results',[]))!=query.get('results_count')):
                return {**proof,'reason':'无法确认每个已开始请求都已结束。'}
        if sum(e['phase']=='maps_query_started' for e in events)!=len(queries):
            return {**proof,'reason':'仍有无法对应的原始请求。'}
        # Older snapshots lack the process-exit flag. A persisted, parsed detail
        # navigation receipt can still establish that the browser returned normally.
        for run in runs:
            raw=run.get('raw_observations',[])
            legacy_navigation=bool(raw and all(isinstance(row.get('detail_navigation'),dict) for row in raw)
                                   and (run.get('request_count') or legacy_verification)
                                   and 'PUBLIC_MAPS_PROCESS_TIME_BUDGET_REACHED' not in run.get('error',''))
            if run.get('browser_stopped',legacy_navigation) is not True:
                return {**proof,'reason':'浏览器退出回执不足，暂不能确认请求已经停止。'}
        proof['in_flight']=False
        members=db.execute('SELECT * FROM dashboard_map_members WHERE run_id=?',(task['id'],)).fetchall()
        conflicts=db.execute('SELECT * FROM dashboard_map_conflicts WHERE run_id=?',(task['id'],)).fetchall()
        try:
            self._check_saved_results(capture,members,conflicts)
        except (KeyError,ValueError,RuntimeError):
            return {**proof,'reason':'已保存记录无法和部分回执逐条对应。'}
        proof['saved_count']=len(members)
        for row in members:
            saved=db.execute('SELECT provider_result_id FROM lead_discovery_results WHERE id=?',(row['merchant_id'],)).fetchone()
            if not saved or saved[0]!=json.loads(row['result_json'])['provider_result_id']:
                return {**proof,'reason':'商家保存记录与地图来源编号无法对应。'}
        if conflicts:
            proof['source_conflicts']=len(conflicts)
        if not self._contacts_accounted_for(task,members):
            return {**proof,'reason':'还有联系方式处理结果需要先对账。'}
        head=self._queue_head(db)
        if not (finishing_here or self.pause_file.exists()) or not head or head['id']!=task['id']:
            return {**proof,'reason':'仅可处理已暂停批次的当前阻塞城市。'}
        if kind=='platform_restriction':
            return {**proof,'allowed':legacy_verification,'reason':'地图来源要求验证或限流。继续前请先确认访问恢复；系统不会自动推进。'}
        if conflicts and kind in ('unknown','incomplete_details') and not proof['gaps']:
            kind='source_conflict'
        if kind=='unknown' and self._can_set_aside(db,task):
            kind='reconciled_failure'
        if kind not in ('network_error','incomplete_details','source_conflict','reconciled_failure'):
            return {**proof,'reason':'本轮中断原因仍需核查，暂不继续采集。'}
        return {**proof,'kind':kind,'allowed':True,'auto_allowed':True,'reason':'任务已停止，已有记录已对账。可以保留资料并跳过。'}

    def skip_saved_conflict(self,run_id):
        # User sets this city aside, preserving failed receipts and data. No replay.
        with closing(self._db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if not self.pause_file.exists():raise ValueError('请先暂停地图队列，再标记异常城市')
            head=self._queue_head(db)
            if not head or head['id']!=run_id or head['status'] not in ('failed','interrupted'):
                raise ValueError('只有当前失败或中断的城市可以标记异常并跳过')
            task=db.execute('SELECT * FROM dashboard_map_tasks WHERE id=?',(run_id,)).fetchone()
            events,receipts=self._isolation_receipts(db,run_id)
            if task['status'] not in ('failed','interrupted') or not any(r['status']=='failed' for r in receipts) or any(r['status']=='running' for r in receipts) or self.active_request_id or db.execute("SELECT 1 FROM dashboard_map_tasks WHERE status='running'").fetchone():
                raise ValueError('执行权或失败回执尚未确认，不能跳过')
            partial=self._partial_skip(db,task,json.loads(task['collector_json']),events,receipts)
            if not partial['allowed']:
                raise ValueError(partial['reason'])
            reason=task['error'] or next((r['error'] for r in reversed(receipts) if r['error']), '') or '原请求状态需核查'
            self._set_aside(db,run_id,reason,'user_set_aside_partial',partial)

    def process_one(self):
        with closing(self._db()) as db, db:
            head=self._queue_head(db)
            running=db.execute("SELECT id FROM dashboard_map_tasks WHERE status='running' AND phase='contact_checks' AND contact_job IS NOT NULL ORDER BY rowid LIMIT 1").fetchone()
            candidate=running or head
            task=db.execute('SELECT t.*,q.city,q.state FROM dashboard_map_tasks t JOIN retail_city_queue q ON q.id=t.city_id WHERE t.id=?',(candidate['id'],)).fetchone() if candidate else None
            if task and not running and head['status'] in ('failed','interrupted'):
                batch=self._batches(db).get(task['id']) if self.pause_reason()=='failure' else None
                if not batch or not batch['safe_skip'] or not task['contact_job']:
                    return False
                # Contact checks may have finished after the map interruption.
                # Re-read both the pause reason and the head under the claim lock.
                db.execute('BEGIN IMMEDIATE')
                latest=self._queue_head(db)
                if self.pause_reason()!='failure' or not latest or latest['id']!=task['id'] or latest['status']!='failed':
                    return False
                task=db.execute('SELECT * FROM dashboard_map_tasks WHERE id=?',(latest['id'],)).fetchone()
                return self._auto_set_aside(db,task)
        if not task or task['status'] in ('failed','interrupted'):return False
        if task['status']=='running':
            if task['phase']=='contact_checks' and task['contact_job'] is not None:
                try:return self._check_contacts(task)
                except Exception as exc:
                    self._fail(task['id'],exc)
                    return True
            return False
        if task['status']!='queued':return False
        run_id=task['id'];self.active_request_id=run_id
        try:
            with closing(self._db()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                if self.pause_file.exists() or db.execute("SELECT 1 FROM dashboard_map_tasks WHERE status='running'").fetchone():return False
                head=self._queue_head(db)
                if not head or head['id']!=run_id or head['status']!='queued':return False
                if not db.execute("UPDATE dashboard_map_tasks SET status='running',phase='maps_search',instance=?,updated_at=?,attempts=attempts+1,error='' WHERE id=? AND status='queued'",(self.instance,now(),run_id)).rowcount:return False
                db.execute("INSERT INTO job_runs(run_id,stage,business_date,status,process_id,dry_run) VALUES(?,'inventory_maps',?,'running',?,0)",(run_id,now()[:10],os.getpid()))
            result=self.collector(task['city'],task['state'],run_id=run_id,observe=lambda e:self._progress(run_id,e))
            with closing(self._db()) as db, db:
                db.execute('BEGIN IMMEDIATE')
                ids,hints=self._save_results(db,task,result)
                contact_job=str(uuid.uuid5(uuid.UUID(run_id),'map-contacts')) if ids else ''
                db.execute('UPDATE dashboard_map_tasks SET collector_json=?,coverage=?,phase=?,contact_job=?,updated_at=? WHERE id=?',
                           (json.dumps(result,ensure_ascii=False),result.get('coverage') or task['coverage'],'saving_results',contact_job,now(),run_id))
            # Eligible merchants can be checked independently even if a category
            # receipt later proves incomplete. Conflicted or unverified rows were
            # excluded by _save_results; the city itself still remains blocked.
            if ids:self.enrichment.submit(ids,website_hints=hints,job_id=contact_job)
            with closing(self._db()) as db, db:
                members=db.execute('SELECT * FROM dashboard_map_members WHERE run_id=?',(run_id,)).fetchall()
                conflicts=db.execute('SELECT * FROM dashboard_map_conflicts WHERE run_id=?',(run_id,)).fetchall()
                outcomes=self._category_receipts(result,members,conflicts)
                self._check_saved_results(result,members,conflicts)
                db.execute('INSERT INTO dashboard_map_events(run_id,event_json,created_at) VALUES(?,?,?)',(run_id,json.dumps({'phase':'category_receipts','categories':outcomes},ensure_ascii=False),now()))
                db.execute("UPDATE dashboard_map_tasks SET phase='contact_checks',updated_at=? WHERE id=?",(now(),run_id))
                current=db.execute('SELECT * FROM dashboard_map_tasks WHERE id=?',(run_id,)).fetchone()
            return self._check_contacts(current)
        except Exception as exc:
            self._fail(run_id,exc)
            return True
        finally:self.active_request_id=None

    @staticmethod
    def _business_identity(item):
        name=normalize_business_name(item.get('business_name') or '')
        address=normalize_address(item.get('formatted_address') or '')
        city=(item.get('city') or '').casefold()
        state=(item.get('state') or '').upper()
        return (name,address,city,state) if all((name,address,city,state)) else None

    def _reconcile_saved(self,db,run_id,capture,*,apply=True):
        unconfirmed=[query.get('query_family') or '未知类别' for query in capture.get('queries',[])
                     if query.get('status') not in ('ok','partial')]
        if unconfirmed:
            raise ValueError('、'.join(unconfirmed)+' 的请求终态尚未确认')
        categories=list(self._capture_categories(capture))
        events=[json.loads(row[0]) for row in db.execute('SELECT event_json FROM dashboard_map_events WHERE run_id=?',(run_id,))]
        for q,_run,_rejected in categories:
            finished=[e for e in events if e.get('phase')=='maps_query_finished'
                      and e.get('query_family')==q['query_family'] and e.get('snapshot_id')==q['snapshot_id']]
            if len(finished)!=1:raise ValueError('类别结束事件无法唯一对应原回执')
        members=db.execute('SELECT * FROM dashboard_map_members WHERE run_id=?',(run_id,)).fetchall()
        conflicts=db.execute('SELECT * FROM dashboard_map_conflicts WHERE run_id=?',(run_id,)).fetchall()
        saved=[(json.loads(row['result_json']),row['merchant_id']) for row in members]
        captured={item['provider_result_id']:item for item in capture['results']}
        observed={item['provider_result_id'] for _,run,_ in categories for item in run['results']}
        recorded=saved+[(json.loads(row['result_json']),row['merchant_id']) for row in conflicts]
        recorded_keys={item['provider_result_id'] for item,_ in recorded}
        if observed!=set(captured) or len(captured)!=len(capture['results']) or len(recorded_keys)!=len(recorded):
            raise ValueError('原采集和已保存商家无法逐来源核对')
        extra=recorded_keys-captured.keys()
        inactive={'outside_active_city','location_review','rejected'}
        archived_members=[json.loads(row['result_json']) for row in members
                          if row['validation_status'] in inactive and json.loads(row['result_json'])['provider_result_id'] in extra]
        if {item['provider_result_id'] for item in archived_members}!=extra:
            raise ValueError('额外的已保存商家无法确认属于可保留的历史证据')
        if extra:
            self._verify_archived_members(run_id,categories,events,archived_members)
        if any(captured.get(item['provider_result_id'])!=item for item,_ in recorded if item['provider_result_id'] not in extra):
            raise ValueError('原采集和已保存商家无法逐来源核对')
        members=[dict(row) for row in members]
        conflicts=list(conflicts)
        for key in sorted(captured.keys()-recorded_keys):
            item=captured[key]
            identity=self._business_identity(item)
            matches=[merchant_id for other,merchant_id in saved if identity and self._business_identity(other)==identity]
            if len(matches)!=1:
                raise ValueError('缺失来源编号无法唯一对应已保存的冲突证据')
            # Preserve the missing observation separately. Never turn it into an alias.
            if apply:
                self._retain_conflict(db,run_id,item,matches)
            conflicts.append({'result_json':json.dumps(item,ensure_ascii=False)})
            for member in members:
                if member['merchant_id']==matches[0]:
                    member['validation_status']='location_review'
        return members,self._category_receipts(capture,members,conflicts)

    def _verify_archived_members(self,run_id,categories,events,members):
        current_ids={q['snapshot_id'] for q,_run,_rejected in categories}
        remaining={item['provider_result_id']:item for item in members}
        for event in events:
            snapshot=event.get('snapshot_id')
            if event.get('phase')!='maps_query_finished' or not snapshot or snapshot in current_ids:
                continue
            try:
                if str(uuid.UUID(snapshot))!=snapshot:continue
                raw=json.loads((self.directory/run_id/(snapshot+'.json')).read_text(encoding='utf8'))
                raw['query_family']=event['query_family']
                proof={'status':raw['status'],'queries':[event],'query_runs':[raw]}
                self._validate_capture(proof)
            except (KeyError,OSError,ValueError,RuntimeError):
                continue
            for item in raw['results']:
                key=item['provider_result_id']
                if remaining.get(key)==item:
                    del remaining[key]
        if remaining:
            raise ValueError('历史商家缺少可对账的原始类别快照')

    def _link_saved_contacts(self,db,task,members,*,apply=True):
        eligible=[row for row in members if row['validation_status'] not in ('outside_active_city','location_review','rejected')]
        if not eligible:return ''
        job=str(uuid.uuid5(uuid.UUID(task['id']),'saved-map-contacts'))
        if db.execute('SELECT 1 FROM evidence.enrichment_jobs WHERE id=?',(job,)).fetchone():
            links=db.execute("""SELECT m.merchant_id,i.merchant_id AS recorded
                FROM evidence.enrichment_membership m LEFT JOIN evidence.enrichment_items i
                ON i.job_id=m.owner_job_id AND i.merchant_id=m.merchant_id WHERE m.job_id=?""",(job,)).fetchall()
            if any(row['recorded'] is None for row in links) or {row['merchant_id'] for row in links}!={row['merchant_id'] for row in eligible}:
                raise ValueError('已恢复的联系方式任务与商家不一致')
            return job
        if apply:
            db.execute('INSERT INTO evidence.enrichment_jobs VALUES(?,?)',(job,now()))
        for row in eligible:
            merchant_id=row['merchant_id']
            linked=db.execute("""SELECT owner_job_id FROM evidence.enrichment_membership m
                JOIN evidence.enrichment_items i ON i.job_id=m.owner_job_id AND i.merchant_id=m.merchant_id
                WHERE m.job_id=? AND m.merchant_id=?""",(task['contact_job'],merchant_id)).fetchone()
            prior=db.execute('SELECT job_id FROM evidence.enrichment_items WHERE merchant_id=?',(merchant_id,)).fetchall() if linked is None else [linked]
            if len(prior)>1:raise ValueError('联系方式回执归属不唯一，需人工核对')
            if prior:
                owner=prior[0][0]
            else:
                owner=job
                hints=json.dumps([row['website']] if row['website'] else [])
                if apply:
                    db.execute("""INSERT INTO evidence.enrichment_items(job_id,merchant_id,state,updated_at,hints_json)
                        VALUES(?,?,'queued',?,?)""",(job,merchant_id,now(),hints))
            if apply:
                db.execute('INSERT INTO evidence.enrichment_membership VALUES(?,?,?)',(job,owner,merchant_id))
        return job

    def _recovery_failure_receipt(self,db,task):
        run_id=task['id']
        if (task['status'],task['phase']) not in (
                ('failed','saving_results'),('failed','contact_checks'),('skipped','deferred_user_review')):
            raise ValueError('本城当前阶段没有可恢复的保存回执')
        receipts=db.execute("""SELECT * FROM job_runs WHERE stage='inventory_maps'
            AND (run_id=? OR run_id GLOB ?) ORDER BY COALESCE(finished_at,started_at) DESC""",
            (run_id,run_id+':failed:*')).fetchall()
        failed=next((row for row in receipts if row['status']=='failed'),None)
        if (not failed or not failed['process_id'] or not failed['started_at'] or not failed['finished_at']
                or any(row['status']=='running' for row in receipts)):
            raise ValueError('原请求的执行归属或失败终态尚未确认')
        return failed

    def run_receipts(self,run_id):
        with closing(self._db()) as db:
            db.execute('ATTACH DATABASE ? AS evidence',(str(self.enrichment.path),))
            db.execute('BEGIN')
            task=db.execute("""SELECT t.*,q.city FROM dashboard_map_tasks t
                JOIN retail_city_queue q ON q.id=t.city_id WHERE t.id=?""",(run_id,)).fetchone()
            if not task:raise ValueError('地图任务不存在')
            capture=json.loads(task['collector_json'])
            events=[json.loads(row[0]) for row in db.execute(
                'SELECT event_json FROM dashboard_map_events WHERE run_id=? ORDER BY id',(run_id,))]
            saved=db.execute('SELECT COUNT(*) FROM dashboard_map_members WHERE run_id=?',(run_id,)).fetchone()[0]
            receipts=[dict(row) for row in db.execute("""SELECT run_id,status,started_at,finished_at,error,stop_reason
                FROM job_runs WHERE stage='inventory_maps' AND (run_id=? OR run_id GLOB ?)
                ORDER BY started_at,run_id""",(run_id,run_id+':failed:*'))]
            categories=next((event['categories'] for event in reversed(events) if event.get('phase')=='category_receipts'),[])
            checked={item['snapshot_id']:item for item in categories}
            requests=[]
            for query in capture.get('queries',[]):
                item={key:query.get(key) for key in ('query','query_family','status','stop_reason','terminal_evidence','snapshot_id','error','results_count')}
                item['outcome']=checked.get(query.get('snapshot_id'))
                runs=[run for run in capture.get('query_runs',[]) if run.get('snapshot_id')==query.get('snapshot_id')]
                try:
                    proof={'status':query['status'],'queries':[query],'query_runs':runs}
                    self._validate_capture(proof)
                    item['request_confirmed']=any(e.get('phase')=='maps_query_finished'
                        and e.get('query_family')==query['query_family'] and e.get('snapshot_id')==query['snapshot_id'] for e in events)
                except (KeyError,ValueError,RuntimeError):
                    item['request_confirmed']=False
                requests.append(item)
            recovery=next((event for event in reversed(events) if event.get('phase')=='saved_receipts_reconciled'),None)
            finished=self._finished(db,run_id)
            state='finished' if recovery and finished else 'in_progress' if recovery and task['status']=='running' else 'unavailable'
            reason='原回执已对账并正式结束' if state=='finished' else '正在用原回执完成联系方式阶段' if state=='in_progress' else ''
            if state=='unavailable' and not finished:
                try:
                    self._recovery_failure_receipt(db,task)
                    members,_=self._reconcile_saved(db,run_id,capture,apply=False)
                    self._link_saved_contacts(db,task,members,apply=False)
                    if not self.pause_file.exists():raise ValueError('请先暂停本批，再恢复已有结果')
                    if self.active_request_id or db.execute("SELECT 1 FROM dashboard_map_tasks WHERE status='running'").fetchone():
                        raise ValueError('另有城市正在执行，请等当前城市收尾')
                    state='available'
                    reason='类别与保存证据可以对账，可恢复未完成阶段'
                except (KeyError,ValueError,RuntimeError) as error:
                    reason=str(error)
            contact_rows=db.execute("""SELECT i.state FROM evidence.enrichment_items i
                JOIN dashboard_map_members m ON m.run_id=? AND m.merchant_id=i.merchant_id
                WHERE (? IS NULL OR EXISTS(SELECT 1 FROM evidence.enrichment_membership l
                    WHERE l.job_id=? AND l.owner_job_id=i.job_id AND l.merchant_id=i.merchant_id))""",
                (run_id,task['contact_job'],task['contact_job'])).fetchall()
            skipped=next((event['partial_receipt'] for event in reversed(events) if 'partial_receipt' in event),None)
            return {'id':run_id,'city':task['city'],'status':task['status'],'phase':task['phase'],'saved_count':saved,
                    'error':task['error'],'receipts':receipts,'categories':requests,'contact_job':task['contact_job'],
                    'contact_counts':dict(Counter(row['state'] for row in contact_rows)),
                    'recovery':{'state':state,'reason':reason,'receipt':recovery},
                    'partial_skip':self._partial_skip(db,task,capture,events,receipts),
                    'partial_skip_receipt':skipped}

    def recover_saved(self,run_id):
        """Resume a proven saved round without invoking the map collector."""
        with closing(self._db()) as db, db:
            db.execute('ATTACH DATABASE ? AS evidence',(str(self.enrichment.path),))
            db.execute('BEGIN IMMEDIATE')
            if not self.pause_file.exists():raise ValueError('恢复前必须暂停地图队列')
            task=db.execute('SELECT * FROM dashboard_map_tasks WHERE id=?',(run_id,)).fetchone()
            if not task:raise ValueError('地图任务不存在')
            if self._finished(db,run_id):return True
            if task and task['status']=='running' and task['phase']=='contact_checks' and task['contact_job'] is not None:
                if db.execute("""SELECT 1 FROM dashboard_map_events WHERE run_id=?
                    AND json_extract(event_json,'$.phase')='saved_receipts_reconciled'""",(run_id,)).fetchone():
                    return False
            if self.active_request_id or db.execute("SELECT 1 FROM dashboard_map_tasks WHERE status='running'").fetchone():
                raise ValueError('另有城市正在执行，请等当前城市收尾')
            failed=self._recovery_failure_receipt(db,task)
            try:
                members,outcomes=self._reconcile_saved(db,run_id,json.loads(task['collector_json']))
            except (KeyError,RuntimeError) as error:
                raise ValueError(str(error)) from error
            job=self._link_saved_contacts(db,task,members)
            archive=failed['run_id']
            if db.execute("SELECT 1 FROM job_runs WHERE run_id=? AND stage='inventory_maps' AND status='failed'",(run_id,)).fetchone():
                archive=run_id+':failed:'+str(uuid.uuid4())
                db.execute('UPDATE job_runs SET run_id=? WHERE run_id=?',(archive,run_id))
            db.execute("INSERT INTO job_runs(run_id,stage,business_date,status,process_id,dry_run) VALUES(?,'inventory_maps',?,'running',?,0)",(run_id,now()[:10],os.getpid()))
            db.execute("UPDATE dashboard_map_tasks SET status='running',phase='contact_checks',contact_job=?,error='',updated_at=? WHERE id=?",(job,now(),run_id))
            for event in ({'phase':'category_receipts','categories':outcomes},
                          {'phase':'saved_receipts_reconciled','previous_receipt':archive,'contact_job':job}):
                db.execute('INSERT INTO dashboard_map_events(run_id,event_json,created_at) VALUES(?,?,?)',(run_id,json.dumps(event,ensure_ascii=False),now()))
            current=db.execute('SELECT * FROM dashboard_map_tasks WHERE id=?',(run_id,)).fetchone()
        try:
            return self._check_contacts(current)
        except RuntimeError as error:
            self._fail(run_id,error)
            raise ValueError(str(error)) from error

    def _check_contacts(self,task):
        snapshot=self.enrichment.snapshot(task['contact_job']) if task['contact_job'] else {'items':[],'total':0,'counts':{}}
        items=snapshot['items']
        if any(i['state'] in ('queued','running') or (i['state'] in ('network_error','dependency_unavailable') and i.get('retryable')) for i in items):return False
        if any(i['state'] not in TERMINAL_CONTACT_STATES for i in items):
            raise RuntimeError('联系方式查询存在访问限制或重试耗尽，请核查后恢复')
        with closing(self._db()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            if self._finished(db,task['id']):return True
            expected={r[0] for r in db.execute("SELECT merchant_id FROM dashboard_map_members WHERE run_id=? AND validation_status NOT IN ('outside_active_city','location_review','rejected')",(task['id'],))}
            if snapshot['total']!=len(expected) or {i['merchant_id'] for i in items}!=expected:
                raise RuntimeError('商家数量或身份与联系方式查询回执未对齐')
            if db.execute("UPDATE job_runs SET status='stopped',finished_at=CURRENT_TIMESTAMP,stop_reason=?,actual=? WHERE run_id=? AND stage='inventory_maps' AND status='running'",(FINISH_REASON,len(expected),task['id'])).rowcount!=1:
                raise RuntimeError('地图 Inventory 完成回执缺失或不可提交')
            if db.execute("UPDATE dashboard_map_tasks SET status='finished',phase='finished',finished_at=?,updated_at=? WHERE id=? AND status='running'",(now(),now(),task['id'])).rowcount!=1:
                raise RuntimeError('地图任务完成状态不可提交')
            self._pause_at_batch_boundary(db,task['id'])
        return True

    def work(self):
        self.worker_thread=threading.current_thread()
        while not self.tasks.stop.wait(.5):
            try:self.process_one()
            except Exception as exc:
                self._progress(self.active_request_id or '',{'phase':'worker_error','error':str(exc)[:500]})
                self.tasks.stop.wait(2)

    def retry(self,run_id):
        raise ValueError('原搜索请求或保存状态需先核查，不能直接重新采集；请使用已有回执核对。')

    def pause_reason(self):
        try:
            marker=self.pause_file.read_text(encoding='utf-8')
        except FileNotFoundError:
            return None
        if marker.startswith('用户已暂停'):
            return 'user'
        if marker.startswith('本批遇到异常'):
            return 'failure'
        if marker==BATCH_FINISHED:
            return 'finished'
        return 'confirm'

    def snapshot(self,summary_only=True):
        runs=[]
        with closing(self._db()) as db, db:
            batches=self._batches(db)
            rows=db.execute('''SELECT t.*,q.city,q.state FROM dashboard_map_tasks t JOIN retail_city_queue q ON q.id=t.city_id ORDER BY t.rowid DESC''').fetchall()
            for row in rows:
                r=dict(row);r['source']=SOURCE;r['count']=db.execute('SELECT count(*) FROM dashboard_map_members WHERE run_id=?',(r['id'],)).fetchone()[0]
                r['excluded']=db.execute("SELECT count(*) FROM dashboard_map_members WHERE run_id=? AND validation_status IN ('outside_active_city','location_review','rejected')",(r['id'],)).fetchone()[0]
                capture=json.loads(r['collector_json']); queries=capture.get('queries',[])
                r['batch']=batches.get(r['id'])
                receipts=db.execute("SELECT started_at,status,error FROM job_runs WHERE (run_id=? OR run_id GLOB ?) AND stage='inventory_maps' ORDER BY started_at",(r['id'],r['id']+':failed:*')).fetchall()
                if r['status']=='queued' and any(x['status']=='failed' for x in receipts):
                    r['status']='interrupted';r['error']='此前采集失败，原请求及保存状态需先核查，不能直接重新搜索。'
                history={row[0] for row in db.execute(
                    "SELECT json_extract(event_json,'$.phase') FROM dashboard_map_events WHERE run_id=?",(r['id'],))}
                attempts=[receipt for receipt in receipts if receipt['status']=='failed'] if 'saved_receipts_reconciled' in history else receipts
                r['first_started_at']=(str(attempts[0]['started_at']).replace(' ','T')+'Z') if attempts and attempts[0]['started_at'] else None
                r['last_started_at']=(str(attempts[-1]['started_at']).replace(' ','T')+'Z') if attempts and attempts[-1]['started_at'] else None
                anomalies=[]
                grouped={}
                for item in capture.get('results',[]):
                    name=item.get('business_name') or '';addr=item.get('formatted_address') or '';city=item.get('city') or '';state=item.get('state') or ''
                    if name and addr and city and state and item.get('provider_result_id'):
                        key=(normalize_business_name(name),normalize_address(addr),city.casefold(),state.upper())
                        grouped.setdefault(key,[]).append(item)
                for items in grouped.values():
                    if len({x['provider_result_id'] for x in items})>1:
                        anomalies.append({'kind':'资料异常 · 来源编号冲突','reason':items[0]['business_name']+' 名称与地址相同但来源编号不同，保留原始资料，待核查'})
                for member in db.execute("SELECT result_json FROM dashboard_map_members WHERE run_id=? AND validation_status='location_review'",(r['id'],)):
                    item=json.loads(member['result_json']);detail=item.get('raw_payload') or {}
                    anomalies.append({'kind':'资料异常 · 商家身份待核查','reason':str(item.get('business_name') or '未命名商家')+'：'+str(detail.get('detail_error') or '身份或所在地未确认')})
                shown_conflicts={self._business_identity(items[0]) for items in grouped.values()
                                 if len({item['provider_result_id'] for item in items})>1}
                for conflict in db.execute('SELECT result_json,reason FROM dashboard_map_conflicts WHERE run_id=?',(r['id'],)):
                    item=json.loads(conflict['result_json'])
                    if self._business_identity(item) not in shown_conflicts:
                        anomalies.append({'kind':'资料异常 · 来源编号冲突','reason':str(item.get('business_name') or '未命名商家')+'：'+conflict['reason']})
                for q in queries:
                    if q.get('terminal_evidence')=='single_place':
                        anomalies.append({'kind':'覆盖有限','reason':str(q.get('query_family',''))+' 返回单店详情，覆盖范围未确认'})
                    elif q.get('stop_reason') in ('max_results','result_limit','scroll_limit','time_budget_limit','time_budget','budget_limit'):
                        anomalies.append({'kind':'覆盖有限','reason':str(q.get('query_family',''))+' 达到采集上限'})
                category_row=db.execute("SELECT event_json FROM dashboard_map_events WHERE run_id=? AND json_extract(event_json,'$.phase')='category_receipts' ORDER BY id DESC LIMIT 1",(r['id'],)).fetchone()
                r['category_outcomes']=json.loads(category_row[0]).get('categories',[]) if category_row else []
                r['incomplete']=r['count']-r['excluded'];r['progress_at']=r['updated_at'];r['page']=len(queries)
                single=[q.get('query_family','') for q in queries if q.get('terminal_evidence')=='single_place']
                if single and '单店详情页已读取' not in r['coverage']:
                    r['coverage']+=' 单店详情页已读取（'+ '、'.join(single) +'）；该类别搜索覆盖范围未确认。'
                reviewed=[c for c in r['category_outcomes'] if c.get('review_records')]
                if reviewed:
                    r['coverage']+=' 资料待核实：'+'；'.join(str(c['query_family'])+' '+str(len(c['review_records']))+' 条（'+str(c.get('exception') or '资料不完整')+'）' for c in reviewed)+'。'
                    for category in reviewed:
                        anomalies.append({'kind':'资料异常 · 商家资料待核查','reason':str(category.get('query_family') or '未知类别')+'：'+str(len(category['review_records']))+' 条；'+str(category.get('exception') or '资料不完整')})
                r['retry_allowed']=False;r['retry_block_reason']='原请求及保存状态需先核查，不能直接重新搜索。' if r['status'] in ('failed','interrupted') else None
                r['skip_allowed']=False
                if r['status'] in ('failed','interrupted') and capture.get('query_runs') and self.pause_file.exists():
                    proof=self._partial_skip(db,row,capture,*self._isolation_receipts(db,r['id']))
                    r['skip_allowed']=proof['allowed']
                    r['retry_block_reason']=proof['reason']
                r['coverage_status']='bounded';r['source_attempts']=None;r['source_responses']=None
                if r['status']=='finished' and not self._finished(db,r['id']):
                    r['status']='interrupted';r['error']='地图任务缺少一致的 Inventory 完成回执，需要核查。';r['retry_allowed']=False
                if r['status']=='running' and (r['phase']!='contact_checks' or r['contact_job'] is None) and self.active_request_id!=r['id']:
                    r['status']='interrupted';r['error']='地图执行进程已退出或归属未确认，需要核查已保存结果后恢复。';r['retry_allowed']=False
                contacts=self.enrichment.snapshot(r['contact_job']) if r['contact_job'] else {'counts':{},'total':0}
                for item in contacts.get('items',[]):
                    if item.get('state') in ('network_error','dependency_unavailable','access_blocked','identity_review'):
                        result=item.get('result') or {}
                        anomalies.append({'kind':'资料异常 · 联系方式待核查','reason':str(result.get('business_name') or item.get('merchant_id'))+'：'+str(result.get('error') or item.get('state'))[:240]})
                if r['status'] in ('failed','interrupted'):
                    anomalies.append({'kind':'执行失败' if r['status']=='failed' else '执行中断',
                                      'reason':r['error'] or '执行回执待核查'})
                if 'deferred_user_review' in history or r['status']=='skipped':
                    anomalies.append({'kind':'已跳过','reason':'历史跳过记录已保留' if r['status']!='skipped' else r['error']})
                if r['status']=='finished' and 'saved_receipts_reconciled' in history:
                    anomalies.append({'kind':'根因已修复','reason':'本轮原回执已重新对账并正式收尾，资料疑点仍可查阅'})
                r['anomalies']=[{'kind':kind,'reason':reason} for kind,reason in
                                dict.fromkeys((item['kind'],item['reason']) for item in anomalies)]
                maps_state='finished' if r['status'] in ('running','finished') and r['phase'] in ('contact_checks','finished') else r['status']
                r['stage_summary']={'maps':{'state':maps_state,'count':r['count']},'contacts':{**contacts['counts'],'total':contacts['total']}}
                r['stage_summary']['contacts']['websites_verified']=sum(bool(i.get('result',{}).get('website')) and i.get('result',{}).get('confidence')=='matched_public_business' for i in contacts.get('items',[]))
                progress=db.execute('SELECT event_json FROM dashboard_map_events WHERE run_id=? ORDER BY id DESC LIMIT 1',(r['id'],)).fetchone()
                if progress:
                    event=json.loads(progress[0])
                    r['stage_summary']['maps'].update({k:event[k] for k in ('query_family','query_index','total_queries','saved_results') if k in event})
                r.pop('collector_json');runs.append(r)
        return {'runs':runs,'mode':'public_maps_bounded'}

    def merchants(self,run_id):
        with closing(self._db()) as db, db:
            rows=db.execute('''SELECT r.*,m.source_url maps_url,m.website maps_website,m.validation_status maps_status,m.result_json
                FROM dashboard_map_members m JOIN lead_discovery_results r ON r.id=m.merchant_id WHERE m.run_id=? ORDER BY r.business_name,r.id''',(run_id,)).fetchall()
            values=[]
            for row in rows:
                r=dict(row);raw=json.loads(r.pop('result_json'));r.update(provider=SOURCE,source_url=r.pop('maps_url'),website=r.pop('maps_website'),validation_status=r.pop('maps_status'),phone=raw.get('phone') or r['phone'],formatted_address=raw.get('formatted_address') or r['formatted_address'])
                values.append(r)
            return values

"""Bind the Mac dashboard to the Inventory stage on a schema-only, local SQLite database."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3
import sys
import threading
import uuid

ROOT = Path(__file__).resolve().parent
SOURCE = ROOT / "inventory_source"
sys.path.insert(0, str(SOURCE))
import bd_db
import bd_orchestrator
from discovery.models import PlaceSearchResult, ProviderPage
from discovery.providers.mock_provider import MockPlacesProvider
from discovery.providers.seattle_licenses import SeattleLicenses
from outreach_control import RETAIL_QUERY_FAMILIES
from development.local_dashboard_v3_candidate import places


def fixture_provider(city, state):
    pages = {}
    for family in RETAIL_QUERY_FAMILIES:
        query = f"{family} {city} {state}"
        cursors = ["", "2"] if family == RETAIL_QUERY_FAMILIES[0] else [""]
        for cursor in cursors:
            results = []
            if family == RETAIL_QUERY_FAMILIES[0]:
                for i in ([3, 4] if cursor else [1, 2]):
                    key = f"fixture-{state}-{city}-{i}"
                    results.append(PlaceSearchResult("mock", key, key, f"{city} Test Toy Shop {i}",
                        f"{i} Fixture Street, {city}, {state}", city, state,
                        country="US", primary_type="toy_store", source_query=query))
            pages[(query, cursor)] = ProviderPage("mock", query, city, state, cursor, results,
                next_page_cursor="2" if len(cursors) == 2 and not cursor else "")
    return MockPlacesProvider(pages)


class InventoryTasks:
    def __init__(self, directory, live=False):
        self.live = live
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / ("inventory-live.sqlite3" if live else "inventory-fixture.sqlite3")
        bd_db.DB_PATH = str(self.path)
        self.stop = threading.Event()
        self.instance=str(uuid.uuid4())
        self.worker_thread=None
        self.active_request_id=None
        with closing(bd_db.get_db()) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='preview_requests'").fetchone():
                sql = (SOURCE / "schema.sql").read_text()
                statements = [line.strip() for line in sql.split(';') if line.strip()]
                tables = [s for s in statements if s.startswith('CREATE TABLE')]
                indexes = [s for s in statements if s not in tables]
                db.executescript('BEGIN;' + ';'.join(tables + indexes) + """;
                    CREATE TABLE preview_requests(id TEXT PRIMARY KEY, place TEXT UNIQUE, city_id INTEGER UNIQUE);
                    COMMIT;""")

            db.execute("""CREATE TABLE IF NOT EXISTS city_batches(
                request_id TEXT PRIMARY KEY, selection TEXT NOT NULL)""")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dashboard_inventory_progress(
                    run_id TEXT PRIMARY KEY,instance TEXT NOT NULL,phase TEXT NOT NULL,updated_at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dashboard_source_reads(
                    id INTEGER PRIMARY KEY,run_id TEXT NOT NULL,event_json TEXT NOT NULL,created_at TEXT DEFAULT CURRENT_TIMESTAMP);
            """)

    def submit(self, request_id, place_id):
        self.submit_batch(request_id, [place_id])

    def submit_batch(self, request_id, place_ids):
        if not isinstance(request_id, str) or str(uuid.UUID(request_id)) != request_id:
            raise ValueError("请求编号无效")
        if (not isinstance(place_ids, list) or not place_ids or
                not all(isinstance(key, str) for key in place_ids) or len(set(place_ids)) != len(place_ids)):
            raise ValueError("请选择不同的城市")
        selected = [places.unambiguous(key) for key in place_ids]
        if self.live and any(place["state"] != "WA" for place in selected):
            raise ValueError("当前执照来源只支持华盛顿州城市")
        selection = json.dumps(place_ids)
        with closing(bd_db.get_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT selection FROM city_batches WHERE request_id=?", (request_id,)).fetchone()
            if previous:
                if previous[0] != selection:
                    raise ValueError("此编号已用于另一组城市")
                return
            for index, place in enumerate(selected):
                key = place["id"]
                if db.execute("SELECT 1 FROM preview_requests WHERE place=?", (key,)).fetchone():
                    raise ValueError(place["name"] + " 已在队列或历史结果中")
                city = db.execute("""INSERT INTO retail_city_queue(city,state,priority,timezone,status)
                    VALUES(?,?,?,'UTC','preview_waiting')""",(place["name"],place["state"],index+1))
                run_id = request_id if index == 0 else str(uuid.uuid5(uuid.UUID(request_id),key))
                db.execute("INSERT INTO preview_requests VALUES(?,?,?)",(run_id,key,city.lastrowid))
            db.execute("INSERT INTO city_batches VALUES(?,?)",(request_id,selection))

    def retry(self, request_id):
        with closing(bd_db.get_db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT j.*,p.city_id FROM job_runs j
                JOIN preview_requests p ON p.id=j.run_id WHERE j.run_id=?""",(request_id,)).fetchone()
            if not row or not self.can_retry(db,row['city_id'],row['status'],row['error']):
                raise ValueError("该任务需要核查已保存结果，暂不能直接重试")
            if db.execute("SELECT 1 FROM job_runs WHERE stage='inventory' AND status='running'").fetchone():
                raise ValueError("其他 Inventory 正在运行，请稍后重试")
            if db.execute("SELECT 1 FROM system_config WHERE key LIKE 'run_lock:daily_outreach:inventory:%' AND key NOT LIKE '%acquired_at' AND value<>'released'").fetchone():
                raise ValueError("执行锁尚未释放，需要核查后再重试")
            # Preserve the failed attempt and its original error.
            archived = request_id + ':failed:' + str(uuid.uuid4())
            db.execute("UPDATE job_runs SET run_id=? WHERE run_id=?", (archived,request_id))
            db.execute("UPDATE retail_city_queue SET status='preview_waiting' WHERE id=?", (row['city_id'],))

    @staticmethod
    def can_retry(db, city_id, status, error):
        if status != 'failed' or not any(word in (error or '').lower() for word in
                ('ssl','urlopen','timed out','connection')):
            return False
        return (not db.execute("SELECT 1 FROM provider_request_audit WHERE active_city_id=?",(city_id,)).fetchone()
                and not db.execute("SELECT 1 FROM lead_discovery_results WHERE active_city_id=?",(city_id,)).fetchone())

    def record_progress(self, request_id, phase, event=None):
        # Progress is observational: a busy database or malformed event must not
        # invalidate saved merchants or an already committed Inventory receipt.
        try:
            with closing(sqlite3.connect(self.path,timeout=5)) as db, db:
                db.execute("INSERT OR REPLACE INTO dashboard_inventory_progress VALUES(?,?,?,strftime('%Y-%m-%dT%H:%M:%fZ','now'))",
                           (request_id,self.instance,phase))
                if event is not None:
                    db.execute("INSERT INTO dashboard_source_reads(run_id,event_json) VALUES(?,?)",
                               (request_id,json.dumps(event,ensure_ascii=False)))
            return True
        except Exception:
            return False

    def work(self):
        self.worker_thread=threading.current_thread()
        while not self.stop.wait(.3):
            with closing(bd_db.get_db()) as db:
                # Only advance beyond rows with both the terminal city and the committed job receipt.
                row = db.execute("""SELECT p.id,p.place,q.id AS city_id,q.city,q.state,j.run_id
                    FROM preview_requests p JOIN retail_city_queue q ON q.id=p.city_id
                    LEFT JOIN job_runs j ON j.run_id=p.id
                    WHERE NOT (q.status='search_matrix_exhausted' AND
                        COALESCE(j.stop_reason,'')='city_closed_waiting_for_user_selection' AND
                        COALESCE(j.status,'')='stopped' AND j.finished_at IS NOT NULL)
                    ORDER BY p.rowid LIMIT 1""").fetchone()
                if row is None or row["run_id"] is not None:
                    continue
                request_id, city_id = row["id"], row["city_id"]
                day = bd_orchestrator.business_date_shanghai()
                if not bd_db.start_job_run(request_id, "inventory", day, dry_run=False):
                    continue
                self.active_request_id=request_id
                try:
                    self.record_progress(request_id,'fetching_source')
                    with db:
                        db.execute("UPDATE retail_city_queue SET status='active',started_at=CURRENT_TIMESTAMP WHERE id=?", (city_id,))
                    bd_orchestrator.stage_inventory(request_id, day, False, fixture_city=city_id,
                        fixture_provider=(SeattleLicenses(row["city"], row["state"], self.path.parent / (request_id+".json"),
                                                            observe=lambda event:self.record_progress(request_id,event["phase"],event))
                                          if self.live else fixture_provider(row["city"], row["state"])),
                        progress=lambda phase:self.record_progress(request_id,phase))
                    self.record_progress(request_id,'finished')
                except Exception as exc:
                    # The city and receipt close atomically. Never overwrite a
                    # successful closeout if a later callback raises.
                    with db:
                        failed = db.execute("""UPDATE job_runs SET status='failed',finished_at=datetime('now'),
                            actual=0,gap=0,stop_reason='',error=? WHERE run_id=? AND NOT EXISTS (
                                SELECT 1 FROM retail_city_queue q WHERE q.id=?
                                AND q.status='search_matrix_exhausted' AND job_runs.status='stopped'
                                AND COALESCE(job_runs.finished_at,'')<>''
                                AND job_runs.stop_reason='city_closed_waiting_for_user_selection')""",
                            (str(exc)[:500],request_id,city_id)).rowcount
                    self.record_progress(request_id,'failed' if failed else 'finished')
                finally:
                    self.active_request_id=None

    def snapshot(self, summary_only=False):
        with closing(bd_db.get_db()) as db, db:
            db.execute("BEGIN")
            source_filter=" AND provider='seattle_active_licenses'" if self.live else ''
            runs = []
            for row in db.execute("""SELECT p.id,p.place,q.id AS city_id,q.city,q.state,q.status AS city_status,
                    j.status AS job_status,j.started_at,j.finished_at,j.stop_reason,j.error FROM preview_requests p
                    JOIN retail_city_queue q ON q.id=p.city_id LEFT JOIN job_runs j ON j.run_id=p.id
                    ORDER BY p.rowid DESC"""):
                run = dict(row)
                run["status"] = ("finished" if run["city_status"] == "search_matrix_exhausted" and run['job_status']=='stopped' and bool(run['finished_at']) and
                    run["stop_reason"] == "city_closed_waiting_for_user_selection" else
                    "failed" if run["job_status"] in ("failed","stopped") else "queued" if not run["job_status"] else "running")
                progress=db.execute("SELECT instance,phase,updated_at FROM dashboard_inventory_progress WHERE run_id=?",(run['id'],)).fetchone()
                run['phase']=progress['phase'] if progress else None
                run['progress_at']=progress['updated_at'] if progress else None
                run['worker_online']=bool(self.worker_thread and self.worker_thread.is_alive())
                if run['status']=='running':
                    if run['worker_online'] and self.active_request_id==run['id']:
                        if not progress or progress['instance']!=self.instance or progress['phase'] in ('finished','failed'):
                            run['phase']='phase_unknown'
                            run['progress_at']=None
                    else:
                        run['status']='interrupted'
                        run['error']='原执行进程已退出或当前执行归属无法确认，需核查后恢复。'
                events=[json.loads(event[0]) for event in db.execute("SELECT event_json FROM dashboard_source_reads WHERE run_id=?",(run['id'],))]
                run['source_attempts']=sum(e['outcome']=='started' for e in events) if events else None
                run['source_responses']=sum(e['outcome']=='received' for e in events) if events else None
                run["excluded"] = db.execute("SELECT COUNT(*) FROM lead_discovery_results WHERE active_city_id=? AND validation_status IN ('rejected','outside_active_city','history_blocked')"+source_filter,(run["city_id"],)).fetchone()[0]
                run["incomplete"] = db.execute("SELECT COUNT(*) FROM lead_discovery_results WHERE active_city_id=? AND validation_status='website_lookup_pending'"+source_filter,(run["city_id"],)).fetchone()[0]
                run["retry_allowed"] = self.can_retry(db,run["city_id"],run["job_status"],run["error"])
                run['retry_block_reason']=None
                if run['retry_allowed']:
                    locked=db.execute("SELECT 1 FROM system_config WHERE key LIKE 'run_lock:daily_outreach:inventory:%' AND key NOT LIKE '%acquired_at' AND value<>'released'").fetchone()
                    active=db.execute("SELECT 1 FROM job_runs WHERE stage='inventory' AND status='running'").fetchone()
                    if locked or active:
                        run['retry_allowed']=False
                        run['retry_block_reason']='执行锁或其他运行尚未结束，需核查后恢复'
                elif run['status'] in ('failed','interrupted'):
                    run['retry_block_reason']='需先核查执行归属或已保存结果，再决定恢复方式' 
                run["page"] = db.execute("SELECT COUNT(*) FROM provider_request_audit WHERE active_city_id=?", (run["city_id"],)).fetchone()[0]
                if summary_only:
                    run["count"] = db.execute("SELECT COUNT(*) FROM lead_discovery_results WHERE active_city_id=?"+source_filter, (run["city_id"],)).fetchone()[0]
                    runs.append(run)
                    continue
                run["merchants"] = [r[0] for r in db.execute("SELECT business_name FROM lead_discovery_results WHERE active_city_id=?"+source_filter+" ORDER BY id", (run["city_id"],))]
                runs.append(run)
            return {"mode":"seattle_active_licenses" if self.live else "inventory_fixture","pages":len(RETAIL_QUERY_FAMILIES)+1,"runs":runs}

    def merchants(self, run_id):
        with closing(bd_db.get_db()) as db:
            return [dict(row) for row in db.execute("""SELECT r.id,r.business_name,r.source_url,r.primary_type,r.validation_status,r.rejection_reason,r.provider,
                r.phone,r.formatted_address,
                COALESCE(c.email,'') email,COALESCE(c.website,r.website,'') website,
                COALESCE(w.stage,'未登记') stage
                FROM lead_discovery_results r JOIN preview_requests p ON p.city_id=r.active_city_id
                LEFT JOIN dashboard_contact c ON c.merchant=r.id
                LEFT JOIN merchant_wecom w ON w.merchant=r.id
                WHERE p.id=?"""+(" AND r.provider='seattle_active_licenses'" if self.live else '')+" ORDER BY r.business_name,r.id",(run_id,))]

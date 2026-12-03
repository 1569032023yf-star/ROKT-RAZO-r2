"""Bounded support report for this package; never reads credentials or a formal DB."""
from collections import Counter
from contextlib import closing
from datetime import datetime,timezone
from http.cookiejar import CookieJar
from pathlib import Path
from urllib.request import build_opener,HTTPCookieProcessor,ProxyHandler,HTTPRedirectHandler
import argparse
import hashlib
import json
import platform
import re
import socket
import sqlite3
import subprocess
import sys

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def concise(value):
    line=str(value or '').splitlines()[0][:400] if value else ''
    line=re.sub(r'\x1b\[[0-9;]*m','',line)
    return re.sub(r'(https?://[^\s?]+)\?[^\s]+',r'\1?[query omitted]',line)

def database_summary(path,kind):
    if not path.is_file():return {'exists':False}
    try:
        with closing(sqlite3.connect(path,timeout=3)) as db:
            db.row_factory=sqlite3.Row;db.execute('PRAGMA query_only=ON')
            names={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            summary={'exists':True,'size':path.stat().st_size,'integrity':db.execute('PRAGMA quick_check').fetchone()[0]}
            if kind=='inventory':
                if 'lead_discovery_results' in names:summary['merchants']=db.execute('SELECT count(*) FROM lead_discovery_results').fetchone()[0]
                if 'dashboard_map_tasks' in names:
                    summary['map_states']={r[0]:r[1] for r in db.execute('SELECT status,count(*) FROM dashboard_map_tasks GROUP BY status')}
                    summary['recent_map_errors']=[{'city':r['city'],'state':r['status'],'error':concise(r['error'])} for r in db.execute("SELECT q.city,t.status,t.error FROM dashboard_map_tasks t JOIN retail_city_queue q ON q.id=t.city_id WHERE t.error<>'' ORDER BY t.updated_at DESC LIMIT 10")]
            elif 'enrichment_items' in names:
                summary['contact_states']={r[0]:r[1] for r in db.execute('SELECT state,count(*) FROM enrichment_items GROUP BY state')}
                summary['recent_failures']=[{'merchant_id':r['merchant_id'],'state':r['state'],'attempts':r['attempts'],'error':concise(json.loads(r['result_json']).get('error'))} for r in db.execute("SELECT merchant_id,state,attempts,result_json FROM enrichment_items WHERE state IN ('network_error','access_blocked','dependency_unavailable') ORDER BY updated_at DESC LIMIT 10")]
            return summary
    except Exception as exc:return {'exists':True,'read_error':type(exc).__name__,'message':concise(exc)}

def collect(data_root,port):
    from browser_runtime import resolve_browser_runtime
    runtime=resolve_browser_runtime(ROOT)
    report={'recorded_at':datetime.now(timezone.utc).isoformat(),'os':platform.system()+' '+platform.release(),
       'python':platform.python_version(),'python_executable':sys.executable,'app_root':str(ROOT),'data_root':str(data_root),
       'port':port,'runtime':runtime,'formal_services_changed':False,
       'scope':'只检查本交付包和指定本机工作目录；不读取.env、Cookie、凭据、原正式数据库、完整进程命令行或环境变量。'}
    if runtime.get('node'):
        try:report['node_version']=subprocess.check_output([runtime['node'],'--version'],text=True,encoding='utf-8',timeout=10).strip()
        except Exception as exc:report['node_error']=type(exc).__name__
    report['source_hashes']={p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in [ROOT/'preview.py',ROOT/'maps_workflow.py',ROOT/'maps_discovery.py',ROOT/'merchant_enrichment.py',ROOT/'package-lock.json'] if p.is_file()}
    client=build_opener(ProxyHandler({}),NoRedirect(),HTTPCookieProcessor(CookieJar()))
    try:
        client.open(f'http://127.0.0.1:{port}/',timeout=4).close()
        queue=json.load(client.open(f'http://127.0.0.1:{port}/api/queue',timeout=4))
        contacts=json.load(client.open(f'http://127.0.0.1:{port}/api/enrichment',timeout=4))
        report['dashboard']={'reachable':True,'queue_states':dict(Counter(r['status'] for r in queue['runs'])),
            'contact_states':contacts['counts'],'contact_worker_error':concise(contacts.get('worker_error'))}
    except Exception as exc:report['dashboard']={'reachable':False,'error':type(exc).__name__,'message':concise(exc)}
    report['inventory']=database_summary(data_root/'seattle-licenses/inventory-live.sqlite3','inventory')
    report['contacts']=database_summary(data_root/'merchant-enrichment.sqlite3','contacts')
    return report

if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('--data-root',type=Path,default=ROOT/'app-data');parser.add_argument('--port',type=int,default=8794)
    parser.add_argument('--output',type=Path);args=parser.parse_args()
    if args.port in (8791,8793) or not 1024<=args.port<=65535:parser.error('只诊断本包独立端口，不读取原8791/8793服务')
    output=args.output or ROOT/'support'/('diagnostics-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'.json')
    report=collect(args.data_root.expanduser().resolve(),args.port)
    output.parent.mkdir(parents=True,exist_ok=True);output.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print('诊断已保存：'+str(output.resolve()))

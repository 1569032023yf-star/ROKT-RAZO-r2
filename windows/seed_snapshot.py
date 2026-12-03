"""Import the packaged business-only snapshot into a new isolated data directory."""
from contextlib import closing
from pathlib import Path
import argparse
import base64
import json
import shutil
import sqlite3
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from inventory_tasks import InventoryTasks
from mail_preview import MailPreview
from maps_workflow import MapsWorkflow
from merchant_enrichment import MerchantEnrichment
from development.local_dashboard_v3_candidate import templates,historical_notes

TABLES={
 'inventory':('retail_city_queue','lead_discovery_results','lead_discovery_hits','lead_discovery_query_state',
  'provider_request_audit','preview_requests','city_batches','job_runs','dashboard_inventory_progress',
  'dashboard_source_reads','dashboard_map_tasks','dashboard_map_members','dashboard_map_batches','dashboard_map_events','dashboard_map_conflicts',
  'dashboard_contact','merchant_wecom','dashboard_mail_preview'),
 'evidence':('enrichment_jobs','enrichment_items','enrichment_membership'),
 'notes':('annotations','source_snapshots','source_observations','historical_snapshots','historical_annotations'),
 'templates':('template_versions','template_assets')}

def restore(snapshot,data_root):
    snapshot=Path(snapshot).resolve();target=Path(data_root).resolve()
    if target.exists():
        raise ValueError('目标数据目录已存在，拒绝覆盖或合并。保留原目录，使用一个新的 --data-root。')
    value=json.loads(snapshot.read_text(encoding='utf-8'))
    if value.get('format')!='rokt-business-snapshot-v1':raise ValueError('业务快照格式无效')
    groups=value.get('databases',{})
    if set(groups)!=set(TABLES):raise ValueError('业务快照分组不完整')
    for group,rows in groups.items():
        if set(rows)-set(TABLES[group]):raise ValueError('快照包含不允许导入的表')
    jobs={r['run_id']:r for r in groups['inventory'].get('job_runs',[])}
    if any(p['id'] not in jobs or jobs[p['id']].get('status')=='running'
           for p in groups['inventory'].get('preview_requests',[])):
        raise ValueError('快照含尚未开始或未结束的原来源任务，拒绝导入后自动执行')
    target.parent.mkdir(parents=True,exist_ok=True)
    stage=Path(tempfile.mkdtemp(prefix='.rokt-import-',dir=target.parent))
    try:
        tasks=InventoryTasks(stage/'seattle-licenses',live=True)
        mail=MailPreview(tasks.path,store=stage/'live-dashboard')
        enrichment=MerchantEnrichment(tasks.path,stage/'merchant-enrichment.sqlite3')
        MapsWorkflow(tasks,enrichment)
        templates._connect(stage/'live-dashboard').close()
        historical_notes._connect(stage/'live-dashboard').close()
        paths={'inventory':tasks.path,'evidence':enrichment.path,
               'notes':stage/'live-dashboard/retained_notes.sqlite3',
               'templates':stage/'live-dashboard/template_workspace.sqlite3'}
        counts={}
        for group,path in paths.items():
            with closing(sqlite3.connect(path)) as db,db:
                db.execute('BEGIN IMMEDIATE')
                for table in TABLES[group]:
                    rows=groups[group].get(table,[])
                    columns={r[1] for r in db.execute('PRAGMA table_info("'+table+'")')}
                    for row in rows:
                        row=dict(row)
                        if not row or set(row)-columns:raise ValueError('快照字段与当前版本不一致：'+table)
                        if table=='job_runs' and row.get('status')=='running':raise ValueError('快照含未结束的执行回执，拒绝导入')
                        if table=='dashboard_map_tasks' and row.get('status') in ('queued','running'):raise ValueError('快照含未结束地图任务，拒绝导入')
                        if table=='enrichment_items' and row.get('state') in ('queued','running'):raise ValueError('快照含未结束联系方式任务，拒绝导入')
                        if table=='enrichment_items' and row.get('state') in ('network_error','dependency_unavailable'):
                            # Historical failures stay recorded; booting on a new
                            # machine must not silently retry old public requests.
                            row['next_attempt']=253402300799
                            row['lease_until']=0
                        keys=list(row)
                        values=[base64.b64decode(row[k]['base64']) if isinstance(row[k],dict) and set(row[k])=={'base64'} else row[k] for k in keys]
                        names=','.join('"'+k+'"' for k in keys)
                        db.execute('INSERT INTO "'+table+'"('+names+') VALUES('+','.join('?' for _ in keys)+')',values)
                    counts[group+'.'+table]=len(rows)
            with closing(sqlite3.connect(path)) as db:
                if db.execute('PRAGMA integrity_check').fetchone()[0]!='ok':raise ValueError('导入后的数据库完整性检查失败')
                db.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        (stage/'IMPORT_RECEIPT.json').write_text(json.dumps({'snapshot':snapshot.name,'source_date':value.get('exported_at'),
          'counts':counts,'note':'仅导入商家及本机资料快照；未读取或修改原 Windows 正式库/配置。'},ensure_ascii=False,indent=2),encoding='utf-8')
        # Renaming a fresh directory makes the snapshot visible only after checks.
        stage.rename(target)
        return counts
    finally:
        if stage.exists():shutil.rmtree(stage)

if __name__=='__main__':
    parser=argparse.ArgumentParser(description='只向新的独立目录导入已采集商家')
    parser.add_argument('--snapshot',type=Path,required=True)
    parser.add_argument('--data-root',type=Path,required=True)
    args=parser.parse_args()
    try:
        counts=restore(args.snapshot,args.data_root)
        print(json.dumps({'data_root':str(args.data_root),'counts':counts},ensure_ascii=False,indent=2))
    except (ValueError,OSError,sqlite3.Error) as exc:
        parser.exit(1,str(exc)+'\n')

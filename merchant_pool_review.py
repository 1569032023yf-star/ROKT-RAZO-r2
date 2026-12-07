"""Resume a bounded public-contact review against the existing local workbench."""
import argparse
from collections import Counter
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time
from uuid import uuid4
from urllib.request import HTTPCookieProcessor, ProxyHandler, build_opener

from merchant_enrichment import MerchantEnrichment, _now, assess
from merchant_workspace import EXCLUDED, classify, identity_contacts, identity_key


ROOT = Path(__file__).resolve().parent
DATA = ROOT / 'app-data'
SOURCE = DATA / 'seattle-licenses' / 'inventory-live.sqlite3'
EVIDENCE = DATA / 'merchant-enrichment.sqlite3'
PILOT = ROOT / 'backup' / 'historical-website-recheck-20261204-005114'
SUBJECT = ('id', 'business_name', 'city', 'state', 'phone', 'formatted_address', 'website')
RETRY = {'network_error', 'dependency_unavailable'}
REVIEW_SCOPE = ('find_website', 'verify_saved_website', 'research_identity')
BASE = 'http://127.0.0.1:8794'


def require_idle_map_queue(queue):
    head = queue.get('maps_queue_head')
    running = any(run.get('source')=='browser_maps' and run.get('status')=='running'
                  for run in queue['runs'])
    if (queue.get('maps_queue_paused') is not True or running
            or head is not None and head.get('status') not in ('failed', 'interrupted')):
        raise RuntimeError('请在地图队列保持暂停且没有在运行的城市时继续。')


def dashboard():
    client = build_opener(ProxyHandler({}), HTTPCookieProcessor(CookieJar()))
    client.open(BASE + '/', timeout=10).close()
    with client.open(BASE + '/api/queue', timeout=60) as response:
        queue = json.load(response)
    require_idle_map_queue(queue)
    with client.open(BASE + '/api/merchant-workspace', timeout=60) as response:
        return json.load(response)['rows']


def disposition(row):
    if row['identity_issue'] or not identity_key(row):
        if (row['business_name'] not in ('','名称未记录') and row['city'] and row['state'] and
                (identity_key(row) or identity_contacts(row)[0])):
            return 'research_identity'
        return 'identity_review'
    if row['validation_status'] in EXCLUDED:
        return 'excluded'
    item = row.get('enrichment') or {}
    if row.get('public_email_saved') or (row['verified'] and row['email']):
        return 'email_verified'
    if item.get('state') in ('queued', 'running'):
        return 'existing_task'
    if row['social_only'] and not identity_contacts(row)[1]:
        return 'social_only'
    terminal = item.get('state')
    if terminal in ('no_public_email', 'not_found', 'access_blocked') or terminal in RETRY and not item.get('retryable'):
        return terminal
    return 'verify_saved_website' if identity_contacts(row)[1] else 'find_website'


def initialize(db):
    db.executescript('''
        CREATE TABLE IF NOT EXISTS review (
            id TEXT PRIMARY KEY, subject TEXT NOT NULL, original_email TEXT NOT NULL,
            reason TEXT NOT NULL, state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
            updated REAL NOT NULL DEFAULT 0, receipt TEXT NOT NULL DEFAULT '{}',
            observation TEXT NOT NULL DEFAULT '{}', published INTEGER NOT NULL DEFAULT 0
        );
    ''')


@contextmanager
def lock(root):
    import msvcrt
    with (root / 'runner.lock').open('a+b') as handle:
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        try:
            yield
        finally:
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def prepare(db):
    import csv
    with (PILOT / 'results.csv').open(encoding='utf-8-sig', newline='') as stream:
        pilot = {r['record_id']: r for r in csv.DictReader(stream)}
    rows = dashboard()
    census = Counter()
    hosts = set()
    with db:
        for row in rows:
            reason = disposition(row)
            original = pilot.get(row['id'])
            state = 'queued' if reason in ('find_website', 'verify_saved_website','research_identity') else reason
            receipt = {}
            if original:
                reason = 'pilot'
                if original['same_email']=='True' and not row['identity_issue'] and identity_key(row):
                    state = 'queued'
                else:
                    old = original['query_state']
                    state = 'email_conflict' if old=='complete' else old
                    receipt = {'state':state,'error':original['query_error'] or
                               '官网公开邮箱与已保存邮箱不同，待确认归属。','prior_receipt':original}
            subject = {key:row.get(key) or '' for key in SUBJECT}
            db.execute('INSERT OR IGNORE INTO review(id,subject,original_email,reason,state,receipt) VALUES(?,?,?,?,?,?)',
                       (str(row['id']),json.dumps(subject,ensure_ascii=False),row['email'],reason,state,
                        json.dumps(receipt,ensure_ascii=False)))
            if reason=='research_identity':
                db.execute("""UPDATE review SET reason=?,state='queued'
                           WHERE id=? AND reason='identity_review' AND attempts=0""",(reason,str(row['id'])))
            census[reason] += 1
            if state == 'queued' and (domain := identity_contacts(row)[1]):
                hosts.add(domain)
    return {'management_rows':len(rows),'identified_with_full_location':sum(
                bool(identity_key(row)) and not row['identity_issue'] for row in rows),
            'complete_location_identity_needs_review':sum(
                bool(identity_key(row)) and row['identity_issue'] for row in rows),
            'identity_or_location_incomplete':sum(not identity_key(row) for row in rows),
            'distinct_saved_domains_to_check':len(hosts),'confirmed_group_membership':dict(census),
            'max_attempts_per_new_query':2,'max_search_pages_per_attempt':2,'max_website_pages_per_attempt':15}


def run_one(db, enrichment, row):
    subject = json.loads(row['subject'])
    domain = identity_contacts(subject)[1]
    hints = [subject['website']] if domain else []
    sleep = 2.0
    if domain:
        started = db.execute('SELECT max(updated) FROM review WHERE id!=? AND updated>0 AND json_extract(subject,\'$.website\') LIKE ?',
                             (row['id'],'%'+domain+'%')).fetchone()[0]
        if started:
            sleep = max(sleep, min(12.0, 12.0-(time.time()-started)))
    time.sleep(sleep)
    if (Path(db.execute('PRAGMA database_list').fetchone()[2]).parent / 'pause').exists():
        return
    with db:
        db.execute('UPDATE review SET attempts=attempts+1,updated=? WHERE id=?',(time.time(),row['id']))
    try:
        observation = enrichment._observe({**subject,'_public_only':True},hints)
        result = assess({**subject,'_public_only':True},observation)
        saved = row['original_email'].strip().casefold()
        if saved and result.get('email') and saved != result['email'].casefold():
            result.update(state='email_conflict',error='官网公开邮箱与已保存邮箱不同，保留原邮箱等待人工确认。')
        result.update(merchant_id=subject['id'],business_name=subject['business_name'],city=subject['city'])
    except Exception as exc:
        observation = {}
        result = {'state':'network_error','error':str(exc)[:700]}
    audit = {key:observation.get(key) for key in ('hinted','error','read_warnings')}
    audit['searches'] = [{key:p.get(key) for key in ('provider','url','status','error','blocked',
                        'query','qualified_candidate_count')} for p in observation.get('searches',[])]
    audit['pages'] = [{key:p.get(key) for key in ('url','requested_url','status','error','blocked')}
                      | {'text_sha256':sha256(p.get('text','').encode()).hexdigest()}
                      for p in observation.get('pages',[])]
    with db:
        db.execute('UPDATE review SET state=?,receipt=?,observation=?,updated=? WHERE id=?',
                   (result['state'],json.dumps(result,ensure_ascii=False),json.dumps(audit,ensure_ascii=False),
                    time.time(),row['id']))


def status(db):
    return {reason:dict(values) for reason, values in _status_counts(db).items()}


def dashboard_progress(data_root, backup_root):
    """Read the existing run snapshot and formal enrichment receipts without claiming work."""
    path = data_root / 'merchant-pool-review-progress.json'
    if not path.is_file():
        return None
    summary = json.loads(path.read_text(encoding='utf-8'))
    counts = Counter()
    for reason in REVIEW_SCOPE:
        counts.update(summary['counts'].get(reason, {}))
    total = counts.total()
    results = summary['results']
    retries = Counter(item['state'] for item in results.values()
                      if item['reason'] in REVIEW_SCOPE and item['state'] in RETRY and item['attempts']==1)
    retry = retries.total()
    pending = counts['queued'] + retry
    finished = total - pending
    candidates = []
    for report_path in backup_root.glob('merchant-pool-review-*/progress.json'):
        try:
            report = json.loads(report_path.read_text(encoding='utf-8'))
            if report['census']==summary['census'] and report['updated_at']>=summary['updated_at']:
                candidates.append((report['updated_at'],report_path.parent))
        except (OSError, ValueError, KeyError):
            continue
    exact = [root for timestamp,root in candidates if timestamp==summary['updated_at']]
    roots = exact or [root for _,root in candidates]
    root = roots[0] if len(roots)==1 else None
    state = 'unknown'
    saved = None
    last_success = None
    if root:
        state = _runner_state(root / 'runner.lock')
        if (root / 'pause').is_file():
            state = 'paused'
        receipt_db = data_root / 'merchant-enrichment.sqlite3'
        review_db = root / 'review.sqlite3'
        if review_db.is_file():
            with closing(sqlite3.connect(review_db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                row=db.execute("""SELECT max(updated) FROM review WHERE reason IN (?,?,?)
                                  AND state IN ('complete','no_public_email') AND updated>0""",REVIEW_SCOPE).fetchone()
                if row[0]:
                    last_success=datetime.fromtimestamp(row[0],timezone.utc).isoformat(timespec='seconds')
        if receipt_db.is_file():
            with closing(sqlite3.connect(receipt_db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                saved = Counter(state for merchant,state in db.execute(
                    'SELECT merchant_id,state FROM enrichment_items WHERE job_id=?',
                    ('merchant-pool-review-'+root.name,))
                    if results.get(str(merchant),{}).get('reason') in REVIEW_SCOPE)
    if state=='unknown' and summary.get('paused'):
        state = 'paused'
    if state=='stopped' and not pending:
        state = 'finished'
    check = summary.get('plan_check')
    return {'total':total,'finished':finished,'retry':retry,'network_retry':retries['network_error'],
            'queued':counts['queued'],'remaining':pending,'network_errors':counts['network_error'],
            'percent':round(100*finished/total,1) if total else None,'email_verified':counts['complete'],
            'saved':None if saved is None else {'total':saved.total(),'email':saved['complete'],
                                               'no_public_email':saved['no_public_email']},
            'plan_check':{k:check[k] for k in ('checked_at','checked','eligible')} if check else None,
            'state':state,'updated_at':summary['updated_at'],'last_success_at':last_success}


def _runner_state(path):
    if os.name!='nt':
        return 'unknown'
    try:
        with path.open('rb') as handle:
            try:
                # Windows denies reads of a byte owned by the worker's exclusive lock.
                return 'stopped' if handle.read(1)==b'0' else 'unknown'
            except PermissionError:
                return 'running'
    except OSError:
        return 'unknown'


def _status_counts(db):
    groups = {}
    for reason,state,count in db.execute('SELECT reason,state,count(*) FROM review GROUP BY reason,state'):
        groups.setdefault(reason,Counter())[state] = count
    return groups


def next_record(db, pilot):
    return db.execute('''SELECT * FROM review WHERE (reason='pilot' OR NOT ?)
        AND ((state='queued' AND attempts<2) OR
             (attempts=1 AND state IN ('network_error','dependency_unavailable') AND updated<?))
        ORDER BY reason='pilot' DESC, reason='research_identity', attempts, reason='verify_saved_website' DESC, id LIMIT 1''',
        (pilot,time.time()-300)).fetchone()


def publish(db, root, *, pilot_only):
    rows = {str(row['id']):row for row in dashboard()}
    pending = db.execute("""SELECT * FROM review WHERE published=0 AND
        state IN ('complete','no_public_email') AND attempts>0 AND reason!='research_identity'
        AND (reason='pilot' OR NOT ?)""",
        (pilot_only,)).fetchall()
    if not pending:
        return 0
    backup = root / 'before-publish-merchant-enrichment.sqlite3'
    with closing(sqlite3.connect(EVIDENCE,timeout=15)) as production:
        if not backup.exists():
            with closing(sqlite3.connect(backup)) as target:
                production.backup(target)
                if target.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise RuntimeError('联系方式证据库备份校验失败。')
        else:
            with closing(sqlite3.connect(backup.as_uri()+'?mode=ro',uri=True)) as target:
                if target.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise RuntimeError('发布前备份完整性校验失败。')
        job = 'merchant-pool-review-' + root.name
        accepted = []
        with production:
            production.execute('BEGIN IMMEDIATE')
            stamp = _now()
            production.execute('INSERT OR IGNORE INTO enrichment_jobs VALUES(?,?)',(job,stamp))
            for task in pending:
                current = rows.get(task['id'])
                subject = json.loads(task['subject'])
                result = json.loads(task['receipt'])
                if (not current or current['identity_issue'] or current['validation_status'] in EXCLUDED or
                        any((current.get(key) or '') != subject[key] for key in SUBJECT) or
                        current['email'] != task['original_email']):
                    continue
                item = {'state':task['state'],'result':result}
                projected = classify({**current,'enrichment':item})
                if not projected.get('public_website_saved') or (
                        task['state']=='complete' and not projected.get('public_email_saved')):
                    continue
                if task['state']=='no_public_email' and (
                        current.get('public_email_saved') or current.get('verified') and current.get('email')):
                    continue
                if production.execute("""SELECT 1 FROM enrichment_items WHERE merchant_id=? AND job_id!=?
                    AND (state IN ('queued','running') OR updated_at>?)""",
                    (current['id'],job,time.strftime('%Y-%m-%dT%H:%M:%S+00:00',time.gmtime(task['updated'])))).fetchone():
                    continue
                inserted = production.execute("""INSERT OR IGNORE INTO enrichment_items
                    (job_id,merchant_id,state,attempts,updated_at,hints_json,result_json) VALUES(?,?,?,?,?,'[]',?)""",
                    (job,current['id'],task['state'],task['attempts'],stamp,task['receipt'])).rowcount
                if inserted:
                    production.execute('INSERT INTO enrichment_membership VALUES(?,?,?)',(job,job,current['id']))
                    production.execute("""INSERT INTO enrichment_attempts
                        (job_id,merchant_id,observed_at,observation_json,result_json) VALUES(?,?,?,?,?)""",
                        (job,current['id'],stamp,task['observation'],task['receipt']))
                accepted.append((task['id'],))
        with db:
            db.executemany('UPDATE review SET published=1 WHERE id=?',accepted)
    return len(accepted)


def report(db, root, *, dashboard_report=False):
    census_path = root / 'census.json'
    if census_path.is_file():
        summary = {'census':json.loads(census_path.read_text(encoding='utf-8')),
                   'counts':status(db), 'updated_at':_now(),
                   'published':dict(db.execute('SELECT state,count(*) FROM review WHERE published=1 GROUP BY state')),
                   'verified_contact_forms':db.execute("""SELECT count(*) FROM review WHERE
                       reason!='research_identity' AND state='no_public_email'
                       AND json_extract(receipt,'$.contact_form_present')=1""").fetchone()[0],
                   'paused':(root / 'pause').exists()}
        eligibility = root / 'plan-check.json'
        if eligibility.is_file():
            summary['plan_check'] = json.loads(eligibility.read_text(encoding='utf-8'))
        path = root / 'progress.json'
        temporary = path.with_suffix('.'+uuid4().hex+'.tmp')
        temporary.write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
        temporary.replace(path)
        if dashboard_report:
            target = DATA / 'merchant-pool-review-progress.json'
            temporary = target.with_suffix('.'+uuid4().hex+'.tmp')
            summary['results'] = {key:{'state':state,'reason':reason,'attempts':attempts,'detail':detail,
                                       'contact_form_present':bool(form)}
                                  for key,state,reason,attempts,detail,form in db.execute("""
                                  SELECT id,state,reason,attempts,json_extract(receipt,'$.error'),
                                      json_extract(receipt,'$.contact_form_present') FROM review
                                  WHERE state!='queued' AND (attempts>0 OR reason='pilot')""")}
            temporary.write_text(json.dumps(summary,ensure_ascii=False),encoding='utf-8')
            temporary.replace(target)


def check_plans(root):
    from mail_preview import MailPreview
    from merchant_workspace import ARCHIVE_NAME, MerchantWorkspace
    from preview import Schedule

    rows = [row for row in dashboard() if row['email'] and not row['identity_issue']
            and row['validation_status'] not in EXCLUDED]
    eligible = []
    blocked = Counter()
    with TemporaryDirectory(dir=root) as scratch:
        target = Path(scratch)
        for path in (SOURCE,EVIDENCE,DATA / ARCHIVE_NAME,DATA / 'live-dashboard' / 'retained_notes.sqlite3'):
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as src:
                with closing(sqlite3.connect(target/path.name)) as dest:
                    src.backup(dest)
        mail = MailPreview(target/SOURCE.name,store=target)
        workspace = MerchantWorkspace(mail,target/ARCHIVE_NAME)
        enrichment = MerchantEnrichment(target/SOURCE.name,target/EVIDENCE.name)
        scheduler = Schedule(mail,lambda:{},workspace=workspace,enrichment=enrichment)
        with closing(mail.connect()) as conn:
            for row in rows:
                conn.execute('SAVEPOINT check_merchant')
                try:
                    scheduler.prepare(conn,[{'merchant_id':row['id'],'to':row['email']}],'merchant-pool-readiness-check')
                    eligible.append(str(row['id']))
                except ValueError as error:
                    blocked[str(error).replace(row['business_name'],'该商家')] += 1
                finally:
                    conn.execute('ROLLBACK TO check_merchant')
                    conn.execute('RELEASE check_merchant')
    details = {'checked_at':_now(),'checked':len(rows),'eligible':len(eligible),
               'eligible_ids':eligible,'blocked':dict(blocked)}
    (root/'plan-check.json').write_text(json.dumps(details,ensure_ascii=False,indent=2),encoding='utf-8')
    return details


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=('prepare','pilot','run','pause','resume','status','publish','check-plans'))
    parser.add_argument('--directory',type=Path,required=True)
    parser.add_argument('--limit',type=int,default=100)
    parser.add_argument('--publish',action='store_true')
    args = parser.parse_args()
    root = args.directory.resolve()
    if not root.is_relative_to(ROOT / 'backup'):
        parser.error('核查数据目录必须位于项目 backup 下。')
    root.mkdir(parents=True,exist_ok=True)
    if args.action == 'pause':
        (root / 'pause').touch()
        return
    if args.action == 'resume':
        (root / 'pause').unlink(missing_ok=True)
        return
    with closing(sqlite3.connect(root / 'review.sqlite3',timeout=15)) as db:
        db.row_factory = sqlite3.Row
        initialize(db)
        if args.action == 'prepare':
            with lock(root):
                result = prepare(db)
                (root / 'census.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
                report(db,root)
            print(json.dumps(result,ensure_ascii=False))
        elif args.action in ('pilot','run'):
            with lock(root):
                enrichment = MerchantEnrichment(SOURCE,root / 'runtime.sqlite3')
                with db:
                    db.execute("""UPDATE review SET state='network_error',receipt=json_object(
                        'state','network_error','error','查询中断且已达到尝试上限') WHERE state='queued' AND attempts>=2""")
                for index in range(max(1,min(10000,args.limit))):
                    while (root / 'pause').exists():
                        report(db,root,dashboard_report=args.publish)
                        time.sleep(5)
                    row = next_record(db,args.action=='pilot')
                    if not row:
                        delayed = db.execute("""SELECT min(updated) FROM review WHERE attempts=1
                            AND state IN ('network_error','dependency_unavailable')
                            AND (reason='pilot' OR NOT ?)""",(args.action=='pilot',)).fetchone()[0]
                        while delayed and time.time()<delayed+301 and not (root/'pause').exists():
                            time.sleep(5)
                        if (root/'pause').exists():
                            continue
                        if not (row:=next_record(db,args.action=='pilot')):
                            break
                    run_one(db,enrichment,row)
                    report(db,root,dashboard_report=args.publish)
                    if args.publish and index%20==19 and not (root/'pause').exists():
                        publish(db,root,pilot_only=args.action=='pilot')
                if args.publish and not (root/'pause').exists():
                    publish(db,root,pilot_only=args.action=='pilot')
                    report(db,root,dashboard_report=True)
        elif args.action == 'publish':
            with lock(root):
                print('published='+str(publish(db,root,pilot_only=False)))
                report(db,root,dashboard_report=True)
        elif args.action == 'check-plans':
            print(json.dumps(check_plans(root),ensure_ascii=False))
            report(db,root,dashboard_report=True)
        print(json.dumps(status(db),ensure_ascii=False))


if __name__ == '__main__':
    main()

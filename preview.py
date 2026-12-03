from http.server import ThreadingHTTPServer
import argparse
import ipaddress
import json
import socket
import sqlite3
import shutil
import webbrowser
from pathlib import Path
from threading import Thread
from development.local_dashboard_v3_candidate.server import Dashboard, handler, ASSETS
from inventory_tasks import InventoryTasks
from mail_preview import MailPreview
from city_recommendations import CityRecommendations
from merchant_enrichment import MerchantEnrichment
import merchant_correspondence
import merchant_mail_plans
from merchant_mail_schedule import Schedule
from development.local_dashboard_v3_candidate import template_qa
from merchant_workspace import ARCHIVE_NAME, MerchantWorkspace, classify
from maps_workflow import MapsWorkflow, STARTUP_PAUSE, UPDATE_VERSION
from uuid import UUID
from urllib.parse import unquote, urlsplit


def offline(*args):
    raise ConnectionError("本机商家看板尚未连接原正式执行器桥接")


def preview_handler(dashboard, tasks, enrichment=None, maps=None):
    dashboard.session_cookie_prefix='rokt_workbench_session'
    if tasks.live:
        dashboard.template_qa_settings = Path(__file__).resolve().parent / 'inventory_source' / '.env'
    mail = MailPreview(tasks.path,store=dashboard.store)
    def mail_settings():
        return template_qa.settings_from(getattr(dashboard,'template_qa_settings',None)) if tasks.live else {}
    enrichment = enrichment or MerchantEnrichment(tasks.path, tasks.path.parent.parent / 'merchant-enrichment.sqlite3')
    maps = maps or MapsWorkflow(tasks,enrichment)
    recommendations = CityRecommendations(tasks.path.parent.parent / "recommendations",tasks,maps=maps)
    merchants = MerchantWorkspace(mail, tasks.path.parent.parent / ARCHIVE_NAME)
    scheduler = Schedule(mail,mail_settings,enrichment=enrichment,workspace=merchants)
    dashboard.mail_scheduler = scheduler
    def queue_snapshot():
        old=tasks.snapshot(summary_only=True)
        for run in old['runs']:
            run['source']='seattle_active_licenses'
            run['coverage']='西雅图市营业执照，按登记城市筛选；只代表该执照来源覆盖。'
        map_runs=maps.snapshot()['runs']
        runs=old['runs']+map_runs
        runs.sort(key=lambda r:r.get('started_at') or r.get('updated_at') or '',reverse=True)
        head=maps.queue_head()
        projected=next((run for run in map_runs if head and run['id']==head['id']),None)
        if projected:
            head={**head,'status':projected['status']}
        anchor=projected or next((run for run in map_runs if run['batch']),None)
        batch=None
        if anchor:
            batch_id=anchor['batch']['id'] if anchor['batch'] else anchor['id']
            cities=[{'id':run['id'],'city':run['city'],'state':run['state'],'status':run['status'],
                     'position':run['batch']['position'] if run['batch'] else 1}
                    for run in map_runs if (run['batch']['id'] if run['batch'] else run['id'])==batch_id]
            cities.sort(key=lambda city:city['position'])
            counts={state:sum(city['status']==state for city in cities) for state in ('finished','skipped','running','queued')}
            counts['blocked']=sum(city['status'] in ('failed','interrupted') for city in cities)
            batch={'id':batch_id,'cities':cities,'counts':counts,'closed':counts['finished']+counts['skipped']==len(cities)}
        return {**old,'runs':runs,'mode':'local_multi_source','maps_queue_paused':maps.pause_file.exists(),
                'maps_queue_head':head,'maps_batch':batch,'maps_update_version':UPDATE_VERSION}
    def maps_run_id(value):
        if not isinstance(value,str) or str(UUID(value))!=value:
            raise ValueError('地图任务编号无效')
        return value
    def enrich_contacts(rows):
        latest = {}
        for item in enrichment.snapshot()['items']:
            latest.setdefault(item['merchant_id'], item)
        return [{**row, 'enrichment':latest.get(row['id'])} for row in rows]
    def merchant_detail(key):
        if key == merchant_mail_plans.TEST_MERCHANT:
            detail = merchant_mail_plans.detail(mail)
            detail['correspondence'] = scheduler.correspondence(key,detail['correspondence'])
            return detail
        detail = merchants.history_detail(key) if merchants.archive.is_file() or isinstance(key,str) else mail.get(key)
        if type(key) is int:
            detail = enrich_contacts([detail])[0]
            detail['lookup_attempts'] = enrichment.attempts_for(key)
            relationship = merchants.source_review(key)
            detail['source_review'] = relationship['pairs']
            detail['source_review_resolved'] = relationship['resolved']
            if relationship['resolved'] and detail['validation_status']=='location_review':
                detail['validation_status']='email_extraction_pending'
            detail = classify(detail)
            detail['correspondence'] = scheduler.correspondence(key,merchant_correspondence.read(mail,key))
        return detail
    def check_retry_destination(contact):
        last = next(iter(contact.get('lookup_attempts',[])),{})
        previous_block = any(page.get('error')=='non_public_url_rejected' for page in last.get('pages',[]))
        if not contact.get('source_review_resolved') and not previous_block:
            return
        website = urlsplit(contact['website'])
        if website.scheme not in ('http','https') or not website.hostname:
            raise ValueError('请先补充并核对商家的官网')
        try:
            answers = socket.getaddrinfo(website.hostname, None, type=socket.SOCK_STREAM)
        except socket.gaierror as error:
            raise ValueError('候选官网当前无法解析，未创建查询任务') from error
        if not answers or any(not ipaddress.ip_address(row[4][0]).is_global for row in answers):
            raise ValueError('候选官网当前解析到非公网地址，未创建查询任务')
    class Preview(handler(dashboard)):
        def do_GET(self):
            path = self.path.split("?",1)[0]
            if path=='/api/mail-schedule':
                if not self.trusted():
                    return self.send(403,{'error':'需要本机会话'})
                return self.send(200,scheduler.status())
            if path == '/api/merchant-workspace' or path.startswith('/api/merchant-record/'):
                if not self.trusted():
                    return self.send(403, {'error':'需要本机会话'})
                try:
                    if path == '/api/merchant-workspace':
                        data = merchants.list(enrichment.snapshot()['items'], queue_snapshot()['runs'])
                        return self.send(200, {**data, 'workspace_version':'20261202-r2-v4-archive-1'})
                    key = unquote(path.rsplit('/',1)[-1])
                    key = int(key) if key.isascii() and key.isdigit() and len(key) < 19 else key
                    return self.send(200, merchant_detail(key))
                except ValueError as error:
                    return self.send(400, {'error':str(error)})
                except sqlite3.Error:
                    return self.send(503, {'error':'商家资料暂时无法读取，请稍后刷新'})
            if path == '/api/enrichment':
                if not self.trusted():
                    return self.send(403, {"error":"需要本机会话"})
                try:
                    return self.send(200, enrichment.snapshot())
                except sqlite3.Error:
                    return self.send(503, {"error":"补充资料记录暂时无法读取，请稍后刷新"})
            if tasks.live and path in ("/workbench", "/queue.js", "/queue.css", "/integration.js", "/integration.css", "/redesign.js", "/redesign.css"):
                if not self.trusted(session=False):
                    return self.send(403, {"error":"仅限本机页面"})
                if path.startswith(("/integration.", "/redesign.")):
                    file=ASSETS / path[1:]
                else:
                    file=Path(__file__).parent / "queue_ui" / {"/workbench":"queue.html","/queue.js":"queue.js","/queue.css":"queue.css"}[path]
                mime="text/html" if path=="/workbench" else "text/javascript" if path.endswith(".js") else "text/css"
                return self.send(200,file.read_bytes(),mime+"; charset=utf-8",session=path=="/workbench")
            if self.path == "/api/mail-plans" or self.path.startswith("/api/contact/"):
                if not self.trusted():
                    return self.send(403, {"error":"需要本机会话"})
                try:
                    result = scheduler.attach(merchant_mail_plans.plans(mail)) if self.path == "/api/mail-plans" else merchant_detail(int(self.path.split("/")[-1]))
                    return self.send(200,result)
                except ValueError as error:
                    return self.send(400,{"error":str(error)})
                except sqlite3.Error:
                    return self.send(503,{"error":"邮件计划暂时无法读取，请刷新后核对"})
            if self.path == "/workspace":
                self.path = "/"
                return super().do_GET()
            if path.startswith('/api/maps-run/'):
                if not self.trusted():return self.send(403,{'error':'需要本机会话'})
                try:
                    return self.send(200,maps.run_receipts(maps_run_id(path.rsplit('/',1)[-1])))
                except ValueError as error:
                    return self.send(400,{'error':str(error)})
                except sqlite3.Error:
                    return self.send(503,{'error':'暂时无法读取地图任务回执，请刷新后重试'})
            if self.path == "/api/queue" or self.path.startswith("/api/queue/"):
                if not self.trusted():
                    return self.send(403, {"error":"需要本机会话"})
                if self.path=='/api/queue':return self.send(200,queue_snapshot())
                run_id=self.path.split('/')[-1]
                mapped=maps.owns(run_id)
                rows=maps.merchants(run_id) if mapped else tasks.merchants(run_id)
                contacts=mail.merge_contacts(rows)
                if mapped:
                    # Contact annotations overlay editable fields; source evidence
                    # and task-specific classification remain attached to this run.
                    contacts=[{**c,**{key:r.get(key) for key in ('provider','source_url','validation_status','formatted_address','phone')}} for c,r in zip(contacts,rows)]
                return self.send(200,[classify(contact) for contact in enrich_contacts(contacts)])
            if self.path != "/api/demo-tasks":
                return super().do_GET()
            if not self.trusted():
                return self.send(403, {"error": "需要本机会话"})
            self.send(200, tasks.snapshot())

        def do_POST(self):
            if self.path not in ("/api/demo-tasks", "/api/queue", "/api/mail-plans", "/api/mail-plan-send", "/api/mail-schedule", "/api/contact", "/api/queue-retry", "/api/maps-queue-control", "/api/maps-skip-conflict", "/api/maps-recover-saved", "/api/city-recommendations", "/api/enrichment", "/api/enrichment-retry", "/api/merchant-mail-refresh"):
                return super().do_POST()
            if not self.trusted(write=True):
                return self.send(403, {"error": "需要本机会话"})
            try:
                size = int(self.headers.get("Content-Length", 0))
                if not 0 < size <= 16000 or self.headers.get_content_type() != "application/json":
                    raise ValueError("请求格式无效")
                body = json.loads(self.rfile.read(size))
                if not isinstance(body,dict):
                    raise ValueError("请求格式无效")
                if self.path == '/api/enrichment':
                    ids=body.get('merchants')
                    if set(body)!={'merchants'} or not isinstance(ids,list) or not ids or len(ids)>100 or any(type(i) is not int or i<=0 for i in ids):
                        raise ValueError('请选择 1–100 条有效商家记录')
                    contacts=[merchant_detail(i) for i in dict.fromkeys(ids)]
                    if any(c['validation_status'] in ('rejected','outside_active_city','location_review','history_blocked') for c in contacts):
                        raise ValueError('所选记录中含已排除商家，请重新选择')
                    for contact in contacts:
                        check_retry_destination(contact)
                    hints={c['id']:[c['website']] for c in contacts if c['website']}
                    job=enrichment.submit(ids,website_hints=hints)
                    return self.send(200, enrichment.snapshot(job))
                if self.path == '/api/enrichment-retry':
                    if set(body)!={'job_id','merchant_id'} or not isinstance(body['job_id'],str) or type(body['merchant_id']) is not int:
                        raise ValueError('补充任务编号无效')
                    contact = merchant_detail(body['merchant_id'])
                    if contact['validation_status'] in ('rejected','outside_active_city','location_review','history_blocked'):
                        raise ValueError('这条商家资料要先核对身份或来源')
                    check_retry_destination(contact)
                    enrichment.retry(body['job_id'],body['merchant_id'],website=contact['website'])
                    return self.send(200,enrichment.snapshot())
                if self.path == "/api/city-recommendations":
                    return self.send(200,recommendations.recommend(body))
                if self.path == "/api/queue-retry":
                    if set(body) != {"request_id"} or not isinstance(body["request_id"],str):
                        raise ValueError("请求编号无效")
                    (maps if maps.owns(body['request_id']) else tasks).retry(body["request_id"])
                    return self.send(200,queue_snapshot())
                if self.path == '/api/maps-queue-control':
                    if set(body)!={'action'} or body['action'] not in ('pause','resume'):
                        raise ValueError('队列操作无效')
                    {'pause':maps.pause_queue,'resume':maps.resume_queue}[body['action']]()
                    return self.send(200,queue_snapshot())
                if self.path == '/api/maps-skip-conflict':
                    if set(body)!={'request_id'} or not isinstance(body['request_id'],str):
                        raise ValueError('请求编号无效')
                    maps.skip_saved_conflict(body['request_id'])
                    return self.send(200,{**queue_snapshot(),'receipt':maps.run_receipts(body['request_id'])})
                if self.path == '/api/maps-recover-saved':
                    if set(body)!={'request_id'}:raise ValueError('需要原地图任务编号')
                    run_id=maps_run_id(body['request_id'])
                    maps.recover_saved(run_id)
                    return self.send(200,{'receipt':maps.run_receipts(run_id)})
                if self.path == "/api/contact":
                    if isinstance(body.get('id'),str):
                        return self.send(200, merchants.save(body))
                    saved = mail.save(body)
                    return self.send(200, merchant_detail(saved['id']))
                if self.path == "/api/merchant-mail-refresh":
                    if not tasks.live or set(body)!={'id'}:
                        raise ValueError('请选择有效的本机商家记录')
                    if body['id']==merchant_mail_plans.TEST_MERCHANT:
                        scheduler.refresh(body['id'],mail_settings())
                        ids={row['message_id'] for row in scheduler.records(body['id'])}
                        result=merchant_mail_plans.refresh_internal(mail,mail_settings(),exclude=ids)
                        return self.send(200,scheduler.correspondence(body['id'],result))
                    if type(body['id']) is not int or body['id']<=0:
                        raise ValueError('请选择有效的本机商家记录')
                    mail.get(body['id'])
                    scheduler.refresh(body['id'],mail_settings())
                    ids={row['message_id'] for row in scheduler.records(body['id'])}
                    legacy=[row for row in merchant_correspondence._outbound(mail,body['id']) if row['message_id'] not in ids]
                    result=merchant_correspondence.refresh(mail,body['id'],mail_settings(),legacy)
                    return self.send(200,scheduler.correspondence(body['id'],result))
                if self.path == "/api/mail-schedule":
                    if not tasks.live:
                        raise ValueError('该入口只供本机正式看板使用。')
                    action=body.pop('action',None)
                    if action in ('pause','resume') and not body:
                        return self.send(200,scheduler.control(action=='pause'))
                    if action=='cancel' and set(body)=={'id','revision'} and type(body['revision']) is int:
                        return self.send(200,scheduler.cancel(body['id'],body['revision']))
                    approval=body.pop('approval',None)
                    if set(body)!={'id','revision','mode','when','local_zone','zones','fold'}:
                        raise ValueError('发送计划字段不完整。')
                    if action=='review':
                        return self.send(200,scheduler.review(body))
                    if action=='confirm':
                        return self.send(200,scheduler.confirm(body,approval))
                    raise ValueError('无法识别邮件计划操作。')
                if self.path == "/api/mail-plan-send":
                    if not tasks.live or set(body)!={'id','confirmed'}:
                        raise ValueError('需要本机计划编号及发送确认。')
                    return self.send(200,merchant_mail_plans.dispatch_internal(
                        mail,template_qa.settings_from(dashboard.template_qa_settings),maps_run_id(body['id']),body['confirmed']))
                if self.path == "/api/mail-plans":
                    if body.get('internal_test') is True:
                        version=body.get('template_version')
                        if set(body)-{'internal_test','template_version'} or (version is not None and
                                (type(version) is not int or version<=0)):
                            raise ValueError('请选择已保存的内部测试模板版本。')
                        return self.send(200,merchant_mail_plans.prepare_internal(mail,version))
                    items = {item['merchant_id']:item for item in enrichment.snapshot()['items']}
                    return self.send(200,mail.create(body,enrichment=items))
                field = "place_ids" if self.path == "/api/queue" else "place_id"
                if not isinstance(body, dict) or set(body) not in ({"request_id", field},{"request_id",field,"source"},{"request_id",field,"source","limit_per_query"}):
                    raise ValueError("请求字段无效")
                source=body.get('source','seattle_active_licenses')
                if source not in ('seattle_active_licenses','browser_maps'):raise ValueError('采集来源无效')
                ids=body[field] if field=='place_ids' else [body[field]]
                if source=='browser_maps':maps.submit_batch(body['request_id'],ids,limit_per_query=body.get('limit_per_query'))
                else:
                    if 'limit_per_query' in body:raise ValueError('每类数量只适用于地图来源')
                    tasks.submit_batch(body['request_id'],ids)
            except ValueError as error:
                return self.send(400, {"error": str(error)})
            except (OSError, TimeoutError):
                if self.path.startswith(('/api/mail-','/api/merchant-mail')):
                    return self.send(503,{"error":"邮件操作暂时无法核对，请先刷新查看已有回执。"})
                message=("补充资料任务暂时无法保存，请刷新任务状态后重试" if self.path.startswith('/api/enrichment') else
                         "选城数据源暂时读取失败，请稍后重试；本次尚未提交城市")
                return self.send(503, {"error":message})
            except sqlite3.Error:
                return self.send(503, {"error":"本机记录暂时无法访问，请刷新状态核对后再试"})
            self.send(200, queue_snapshot() if self.path=='/api/queue' else tasks.snapshot())
    return Preview


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description='ROKT & RAZO 商家开发工作台')
    parser.add_argument("--live-seattle", "--merchant-mode", dest='merchant_mode', action="store_true")
    parser.add_argument('--fixture',action='store_true',help='仅使用隔离测试商家')
    parser.add_argument('--data-root',type=Path,default=Path(__file__).resolve().parent/'preview-data')
    parser.add_argument('--port',type=int,default=None)
    parser.add_argument('--open-browser',action='store_true')
    parser.add_argument('--pause-map-queue',action='store_true',help='保持后续地图城市暂停')
    parser.add_argument('--recover-saved-map-run',help='使用已有回执收尾已保存的地图任务')
    args=parser.parse_args()
    if args.fixture and args.merchant_mode:parser.error('商家模式和测试模式不能同时使用')
    live=not args.fixture
    port=args.port if args.port is not None else (8794 if live else 8795)
    if not 1024<=port<=65535 or port in (8791,8793):
        parser.error('端口须为 1024–65535，且不能占用原桥接8791或原看板8793')
    root=args.data_root.expanduser().resolve()
    if root.exists() and not root.is_dir():parser.error('数据目录必须为文件夹')
    references=Path(__file__).resolve().parent/'reference-data'/'recommendations'
    if references.is_dir():
        for file in references.glob('*.json'):
            target=root/'recommendations'/file.name
            if not target.exists():
                target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(file,target)
    tasks = InventoryTasks(root / ("seattle-licenses" if live else "inventory"), live=live)
    dashboard = Dashboard(store=root / "live-dashboard" if live else root, db=tasks.path, reader=offline)
    enrichment = MerchantEnrichment(tasks.path, root / ('merchant-enrichment.sqlite3' if live else 'fixture-enrichment.sqlite3'))
    maps=MapsWorkflow(tasks,enrichment)
    if args.pause_map_queue and not maps.pause_file.exists():
        maps.pause_file.write_text(STARTUP_PAUSE,encoding='utf-8')
    try:
        server=ThreadingHTTPServer(("127.0.0.1", port), preview_handler(dashboard,tasks,enrichment,maps))
    except OSError as exc:
        parser.exit(1,f'无法监听本机端口 {port}：{exc}\n请保留现有服务，使用 --port 指定其他空闲端口。\n')
    with server:
        if args.recover_saved_map_run:
            finished=maps.recover_saved(args.recover_saved_map_run)
            print(('已按原回执完成地图任务。' if finished else '已按原回执恢复联系方式阶段。')
                  +'后续地图城市保持暂停。',flush=True)
        worker = Thread(target=tasks.work, daemon=True)
        worker.start()
        contact_worker=Thread(target=enrichment.worker,args=(tasks.stop,),daemon=True)
        contact_worker.start()
        maps_worker=Thread(target=maps.work,daemon=True)
        maps_worker.start()
        if live:
            mail_worker=Thread(target=dashboard.mail_scheduler.work,args=(tasks.stop,),daemon=True)
            mail_worker.start()
            Thread(target=dashboard.mail_scheduler.watch_mailbox,args=(tasks.stop,),daemon=True).start()
        url=f'http://127.0.0.1:{port}/#collection'
        print(f'ROKT & RAZO 商家开发工作台\n地址：{url}\n数据目录：{root}',flush=True)
        if args.open_browser:webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            tasks.stop.set()
            worker.join()

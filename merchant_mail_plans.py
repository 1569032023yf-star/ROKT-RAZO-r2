"""Connect immutable dashboard plans to the mailbox receipts for their own merchant."""

from contextlib import closing
import json
from uuid import NAMESPACE_URL, uuid5

from development.local_dashboard_v3_candidate import template_qa, templates
from inventory_source.mail_account import PROFILE
import merchant_correspondence


TEST_MERCHANT = 'internal-mail-test'
TEST_NAME = '内部测试商家'
TEST_RECIPIENT = PROFILE['BD_TEST_EMAIL']
TEST_SENDER = PROFILE['BD_FROM_EMAIL']
CUSTOMER_HOLD = '使用计划下方的整批发送确认入口。'


def _qa_runs(mail):
    with closing(templates._connect(mail.store)) as db:
        return [dict(row) for row in db.execute('''
            SELECT q.*,coalesce(d.sent_confirmed,0) sent_confirmed,d.reply_message_id,d.reply_subject,s.server_message_id
            FROM template_qa_runs q LEFT JOIN template_qa_delivery d USING(message_id)
            LEFT JOIN template_qa_sent_ids s USING(message_id)
            WHERE q.recipient=? ORDER BY q.rowid DESC
        ''',(TEST_RECIPIENT,)) if json.loads(row['snapshot']).get('sender')==TEST_SENDER]


def _entries(mail, plan_id=None):
    with closing(mail.connect()) as db:
        if plan_id is None:
            rows = db.execute('SELECT id,entries FROM dashboard_mail_preview ORDER BY rowid DESC')
        else:
            rows = db.execute('SELECT id,entries FROM dashboard_mail_preview WHERE id=?',(plan_id,))
        return [dict(id=row['id'], entries=json.loads(row['entries'])) for row in rows]


def _matching_run(entry, runs):
    return next((run for run in runs if entry['to']==run['recipient']
                 and entry['version']==run['template_version']
                 and template_qa.same_snapshot(entry,json.loads(run['snapshot']))),None)


def prepare_internal(mail, version=None):
    if version is None:
        run = next((row for row in _qa_runs(mail) if row['sent_confirmed']),None)
        if run is None:
            raise ValueError('没有已核对的内部邮件可使用。可选择已保存模板生成新的内部计划。')
        saved = json.loads(run['snapshot'])
        snapshot = {key:saved[key] for key in (*template_qa.SNAPSHOT_FIELDS,'generated_at')}
    else:
        snapshot, _ = templates.render(mail.store,version,templates.EXAMPLES)
    key = str(uuid5(NAMESPACE_URL,f'rokt-local/{TEST_MERCHANT}/{snapshot["template_id"]}/{snapshot["version"]}'))
    entry = {**snapshot,'merchant_id':TEST_MERCHANT,'city':'内部测试','merchant':TEST_NAME,
             'to':TEST_RECIPIENT,'template':f'{snapshot["template_id"]}@{snapshot["version"]}'}
    with closing(mail.connect()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT entries FROM dashboard_mail_preview WHERE id=?',(key,)).fetchone()
        if previous:
            original, = json.loads(previous['entries'])
            if (original['merchant_id']!=TEST_MERCHANT or original['to']!=TEST_RECIPIENT
                    or not template_qa.same_snapshot(entry,original)):
                raise ValueError('已有内部计划与原回执的快照不符，请核对。')
        else:
            db.execute('INSERT INTO dashboard_mail_preview(id,selection,entries) VALUES(?,?,?)',
                       (key,json.dumps([TEST_MERCHANT]),json.dumps([entry],ensure_ascii=False)))
    return {'id':key}


def _receipt(run):
    return {key:run[key] for key in ('message_id','state','smtp_code','updated_at','sent_confirmed')}


def dispatch_internal(mail, settings, plan_id, confirmed):
    if confirmed is not True:
        raise ValueError('请确认这份计划仅发给指定的内部测试邮箱。')
    entry = next((entry for plan in _entries(mail,plan_id) for entry in plan['entries']
                  if entry['merchant_id']==TEST_MERCHANT and entry['to']==TEST_RECIPIENT),None)
    if entry is None:
        raise ValueError(CUSTOMER_HOLD)
    if settings.get('BD_TEST_EMAIL')!=TEST_RECIPIENT or settings.get('BD_FROM_EMAIL')!=TEST_SENDER:
        raise ValueError('内部测试收件人或发件账号与本机设置不一致。')
    run = _matching_run(entry,_qa_runs(mail))
    if run:
        return {**_receipt(run),'replayed':True}
    prepared, images = templates.render(mail.store,entry['version'],templates.EXAMPLES,allow_deleted=True)
    if not template_qa.same_snapshot(entry,prepared):
        raise ValueError('原计划快照与模板版本不符，未发送。')
    return template_qa.send_prepared(mail.store,mail.path,settings,TEST_RECIPIENT,entry,images)


def plans(mail):
    plans = mail.plans()
    runs = _qa_runs(mail) if any(e['merchant_id']==TEST_MERCHANT for p in plans for e in p['entries']) else []
    with closing(mail.connect()) as db:
        for plan in plans:
            for entry in plan['entries']:
                if entry['merchant_id']==TEST_MERCHANT:
                    run = _matching_run(entry,runs)
                    entry['receipt'] = _receipt(run) if run else None
                else:
                    row = db.execute('''
                        SELECT s.status state,s.sent_at updated_at,s.message_id
                        FROM lead_discovery_results m JOIN final_send_plan p
                            ON m.linked_lead_id=p.lead_id
                        JOIN send_log s ON s.plan_entry_id=p.id AND s.lead_id=p.lead_id
                        WHERE m.id=? AND p.plan_id=? AND p.recipient_email=?
                          AND p.template_id=?
                          AND coalesce(nullif(p.rendered_subject,''),p.subject)=?
                          AND coalesce(nullif(p.rendered_text_body,''),p.body_text)=?
                          AND coalesce(nullif(p.rendered_html_body,''),p.body_html)=?
                          AND s.email=p.recipient_email AND s.subject=? AND s.status='sent'
                        ORDER BY s.id DESC LIMIT 1
                    ''',(entry['merchant_id'],plan['id'],entry['to'],entry['template'],
                         entry['subject'],entry['body'],entry.get('html',''),entry['subject'])).fetchone()
                    entry['receipt'] = dict(row) if row else None
                    entry['hold'] = CUSTOMER_HOLD
    return plans


def _internal_records(mail):
    runs = _qa_runs(mail)
    for plan in _entries(mail):
        for entry in plan['entries']:
            if entry['merchant_id']!=TEST_MERCHANT:
                continue
            run = _matching_run(entry,runs)
            if run:
                yield entry, run


def _messages(records):
    return [{**_receipt(run),'id':'internal:'+run['message_id'],'message_id_count':1,
             'sent_at':run['updated_at'],'email':run['recipient'],'subject':entry['subject'],
             'body':entry['body'],'template':entry['template'],'server_sent':bool(run['sent_confirmed']),
             'server_message_id':run['server_message_id']}
            for entry,run in records]


def detail(mail):
    records = list(_internal_records(mail))
    messages = _messages(records)
    result = merchant_correspondence.read(mail,TEST_MERCHANT,messages)
    for message, (_, run) in zip(result['messages'],records):
        if run['reply_message_id'] and not any(reply['reply_id']==run['reply_message_id'] for reply in message['replies']):
            message['replies'].append({'reply_id':run['reply_message_id'],'subject':run['reply_subject'],
                                       'sender':run['recipient'],'received_at':'','body':''})
    if any(message['replies'] for message in messages):
        result['mail_status'] = '已收到回复'
    elif any(message['server_sent'] or message['state']=='accepted' for message in messages):
        result['mail_status'] = '已发送，等待回复'
    elif messages:
        result['mail_status'] = '已有发送回执，请查看状态'
    return {'id':TEST_MERCHANT,'business_name':TEST_NAME,'city':'内部测试','email':TEST_RECIPIENT,
            'internal_test':True,'correspondence':result}


def refresh_internal(mail, settings, *, exclude=()):
    records = [(entry,run) for entry,run in _internal_records(mail)
               if run['state'] in ('accepted','pending','unknown') and run['message_id'] not in exclude]
    for _,run in records:
        if not run['sent_confirmed']:
            run.update(template_qa.check_delivery(mail.store,settings,{'message_id':run['message_id']}))
    if records:
        merchant_correspondence.refresh(mail,TEST_MERCHANT,settings,_messages(records))
    return detail(mail)['correspondence']

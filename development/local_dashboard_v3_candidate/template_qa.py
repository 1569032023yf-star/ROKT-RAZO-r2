"""One explicitly authorized internal SMTP test per saved version and recipient."""

from contextlib import closing
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesHeaderParser
from email.utils import parseaddr
import imaplib
import json
import re
import smtplib
import sqlite3
import ssl

from . import templates
from inventory_source.mail_account import mail_settings


MAILBOX = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def settings_from(path):
    return mail_settings(path)


def sending_paused(inventory):
    if inventory and inventory.is_file():
        try:
            with closing(sqlite3.connect(inventory.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                flags = dict(db.execute("""SELECT key,value FROM system_config
                    WHERE key IN ('send_pause','manual_pause','risk_gate_status')"""))
            return (flags.get('send_pause','false') != 'false' or flags.get('manual_pause','false') != 'false'
                    or flags.get('risk_gate_status','clear') != 'clear')
        except sqlite3.Error:
            pass
    return True


def qa_state(store, inventory, settings):
    configured = bool(settings.get('BD_SMTP_USER') and settings.get('BD_SMTP_PASS')
                      and MAILBOX.fullmatch(settings.get('BD_FROM_EMAIL', '')))
    tls = (settings.get('BD_SMTP_SSL','true').lower() == 'true'
           and settings.get('BD_SMTP_PORT','465') == '465')
    recipient_configured = bool(MAILBOX.fullmatch(settings.get('BD_TEST_EMAIL','')))
    allowed = (settings.get('ROKT_INTERNAL_QA_ENABLED') == 'true' and settings.get('BD_TEST_MODE') in ('true','false'))
    paused = sending_paused(inventory) or not allowed
    with closing(templates._connect(store)) as conn:
        dry_runs = conn.execute('SELECT count(*) FROM template_dry_runs').fetchone()[0]
        last = conn.execute('SELECT message_id,state,smtp_code,updated_at FROM template_qa_runs ORDER BY rowid DESC LIMIT 1').fetchone()
        delivery = conn.execute('''SELECT d.*,s.server_message_id FROM template_qa_delivery d
                                    LEFT JOIN template_qa_sent_ids s USING(message_id) WHERE d.message_id=?''',
                                (last['message_id'],)).fetchone() if last else None
    return {'smtp_config_present':configured,'smtp_tls_config_supported':tls,'dry_runs':dry_runs,
            'smtp_result':dict(last) if last else None,'recipient_configured':recipient_configured,
            'delivery':dict(delivery) if delivery else None,
            'sending_paused':paused,'ready':configured and tls and recipient_configured and not paused}


MESSAGE_ID = re.compile(r'<[^<>\s"\\]+@[^<>\s"\\]+>')


def _matching_headers(imap, folder, field, value, *limits, address=False, with_uid=False):
    status, _ = imap.select(folder, readonly=True)
    if status != 'OK':
        raise ValueError('无法只读打开邮件文件夹。')
    criterion = (field,) if address else ('HEADER', field)
    status, rows = imap.uid('SEARCH', None, *criterion, '"' + value + '"', *limits)
    if status != 'OK':
        raise ValueError('邮箱未能完成回执查询。')
    for uid in reversed(rows[0].split()[-30:]):
        status, records = imap.uid(
            'FETCH', uid, '(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID IN-REPLY-TO REFERENCES FROM TO SUBJECT DATE AUTO-SUBMITTED)])')
        if status != 'OK':
            raise ValueError('邮箱返回了无法读取的邮件头。')
        for item in records:
            if isinstance(item, tuple):
                header = BytesHeaderParser(policy=policy.default).parsebytes(item[1])
                yield (uid, header) if with_uid else header


def _tencent_alias(original, candidate):
    return bool(MESSAGE_ID.fullmatch(original) and
                re.fullmatch(r'<[0-9A-Fa-f]{16}\+' + re.escape(original[1:]), candidate))


def check_delivery(store, settings, value):
    message_id = value.get('message_id')
    if set(value) != {'message_id'} or not isinstance(message_id, str) or not MESSAGE_ID.fullmatch(message_id):
        raise ValueError('请选择有效的内部测试回执。')
    with closing(templates._connect(store)) as db:
        row = db.execute('SELECT recipient,state,snapshot,updated_at FROM template_qa_runs WHERE message_id=?',
                         (message_id,)).fetchone()
    if not row or row['state'] not in ('accepted', 'pending', 'unknown'):
        raise ValueError('这份回执当前没有可核对的发送结果。')
    recipient = row['recipient']
    snapshot = json.loads(row['snapshot'])
    sender = snapshot.get('sender')
    if (recipient != settings.get('BD_TEST_EMAIL') or sender != settings.get('BD_IMAP_USER')
            or not settings.get('BD_IMAP_PASS') or settings.get('BD_IMAP_SSL') != 'true'
            or settings.get('BD_IMAP_PORT') != '993'):
        raise ValueError('内部测试邮箱配置与发送回执不一致。')
    connection = None
    try:
        connection = imaplib.IMAP4_SSL(settings['BD_IMAP_HOST'], 993, timeout=12,
                                      ssl_context=ssl.create_default_context())
        connection.login(sender, settings['BD_IMAP_PASS'])
        sent = any(str(header['Message-ID']) == message_id and
                   parseaddr(str(header['To']))[1].casefold() == recipient.casefold()
                   for header in _matching_headers(connection, '"Sent Messages"', 'Message-ID', message_id))
        server_id = message_id if sent else None
        if not sent and settings['BD_IMAP_HOST'] == 'imap.exmail.qq.com':
            # Tencent can prepend a transport identifier to a caller-supplied Message-ID.
            # Trust this alias only after validating the actual Sent copy.
            sent_since = (datetime.fromisoformat(row['updated_at']) - timedelta(days=1)).strftime('%d-%b-%Y')
            for header in _matching_headers(connection, '"Sent Messages"', 'TO', recipient,
                                             'SINCE', sent_since, address=True):
                candidate = str(header['Message-ID'])
                if (_tencent_alias(message_id,candidate)
                        and parseaddr(str(header['From']))[1].casefold() == sender.casefold()
                        and parseaddr(str(header['To']))[1].casefold() == recipient.casefold()
                        and str(header['Subject']) == snapshot['subject']):
                    server_id = candidate
                    sent = True
                    break
        reply_id = reply_subject = None
        for thread_id in dict.fromkeys((server_id or message_id, message_id)):
            for field in ('In-Reply-To', 'References'):
                for header in _matching_headers(connection, 'INBOX', field, thread_id):
                    references = MESSAGE_ID.findall(str(header[field]))
                    candidate = str(header['Message-ID'])
                    if (thread_id in references and MESSAGE_ID.fullmatch(candidate)
                            and candidate not in (server_id, message_id)
                            and parseaddr(str(header['From']))[1].casefold() == recipient.casefold()):
                        reply_id, reply_subject = candidate, str(header['Subject'] or '')
                        break
                if reply_id:
                    break
            if reply_id:
                break
    except (OSError, imaplib.IMAP4.error) as error:
        raise ValueError('IMAP 回执核验未完成（' + type(error).__name__ + '）。') from None
    finally:
        if connection is not None:
            try:
                connection.shutdown()
            except OSError:
                pass
    with closing(templates._connect(store)) as db, db:
        db.execute('''INSERT INTO template_qa_delivery VALUES(?,?,?,?,?)
                      ON CONFLICT(message_id) DO UPDATE SET checked_at=excluded.checked_at,
                      sent_confirmed=max(template_qa_delivery.sent_confirmed,excluded.sent_confirmed),
                      reply_message_id=coalesce(template_qa_delivery.reply_message_id,excluded.reply_message_id),
                      reply_subject=coalesce(template_qa_delivery.reply_subject,excluded.reply_subject)''',
                   (message_id, templates._now(), int(sent), reply_id, reply_subject))
        if server_id:
            db.execute('INSERT OR IGNORE INTO template_qa_sent_ids VALUES(?,?)', (message_id, server_id))
        return dict(db.execute('''SELECT d.*,s.server_message_id FROM template_qa_delivery d
                                  LEFT JOIN template_qa_sent_ids s USING(message_id) WHERE d.message_id=?''',
                               (message_id,)).fetchone())


def send_internal(store, inventory, settings, value):
    if (set(value) != {'recipient','version','confirmed'} or value['confirmed'] is not True
            or type(value['version']) is not int or not isinstance(value['recipient'],str)):
        raise ValueError('请选择保存的模板版本，并确认仅发送给内部收件人。')
    recipient = value['recipient'].strip()
    prepared, images = templates.render(store,value['version'],templates.EXAMPLES)
    return send_prepared(store,inventory,settings,recipient,prepared,images)


SNAPSHOT_FIELDS = ('template_id','version','subject','body','html','asset_ids')


def same_snapshot(first, second):
    return all(field in first and field in second and first[field]==second[field]
               for field in SNAPSHOT_FIELDS)


def send_prepared(store, inventory, settings, recipient, prepared, images, *, message_id=None, allow_data=None, sent_at=None):
    if not MAILBOX.fullmatch(recipient) or recipient != settings.get('BD_TEST_EMAIL'):
        raise ValueError('收件人必须与本机明确指定的内部测试邮箱一致。')
    if not qa_state(store,inventory,settings)['ready']:
        raise ValueError('内部发信暂停或 SMTP 配置未通过预检。')
    sender = settings['BD_FROM_EMAIL']
    snapshot, raw = templates.mime_message(prepared,images,sender=sender,recipient=recipient,message_id=message_id,sent_at=sent_at)
    with closing(sqlite3.connect(inventory)) as inventory_db, inventory_db, closing(templates._connect(store)) as db, db:
        # Reserve the template version under the same lock used to confirm its schedule.
        inventory_db.execute('BEGIN IMMEDIATE')
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('''SELECT message_id,state,smtp_code,updated_at,snapshot FROM template_qa_runs
                               WHERE template_version=? AND recipient=?''',(prepared['version'],recipient)).fetchone()
        if previous:
            receipt = dict(previous)
            original = json.loads(receipt.pop('snapshot'))
            if original.get('sender')!=sender or not same_snapshot(original,prepared):
                raise ValueError('这个模板版本已有不同的发信快照，请先核对原回执。')
            return {**receipt,'replayed':True}
        if allow_data is None and inventory_db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='dashboard_mail_dispatch' AND type='table'").fetchone():
            scheduled = inventory_db.execute('''SELECT 1 FROM dashboard_mail_dispatch
                WHERE merchant='internal-mail-test' AND recipient=? AND json_extract(snapshot,'$.version')=?''',
                (recipient,prepared['version'])).fetchone()
            if scheduled:
                raise ValueError('此版本已有定时计划，请在邮件计划中查看或重新安排。')
        message_id = snapshot['message_id']
        db.execute('INSERT INTO template_qa_runs VALUES(?,?,?,?,?,?,?)',
                   (message_id,prepared['version'],recipient,json.dumps({**snapshot,'sender':sender},ensure_ascii=False),
                    'pending',None,templates._now()))

    gate = allow_data or (lambda: not sending_paused(inventory))
    state, code = deliver_smtp(settings,recipient,raw,gate)
    updated_at = templates._now()
    with closing(templates._connect(store)) as db, db:
        db.execute('UPDATE template_qa_runs SET state=?,smtp_code=?,updated_at=? WHERE message_id=?',
                   (state,code,updated_at,message_id))
    return {'message_id':message_id,'state':state,'smtp_code':code,'updated_at':updated_at,'replayed':False}


def deliver_smtp(settings, recipient, raw, allow_data):
    state, code = 'connection_failed', None
    smtp = None
    try:
        smtp = smtplib.SMTP_SSL(settings.get('BD_SMTP_HOST','smtp.exmail.qq.com'),465,
                               timeout=12,context=ssl.create_default_context())
        smtp.login(settings['BD_SMTP_USER'],settings['BD_SMTP_PASS'])
        code, _ = smtp.mail(settings['BD_FROM_EMAIL'])
        if code == 250:
            code, _ = smtp.rcpt(recipient)
            if code in (250,251):
                code = None
                if not allow_data():
                    state = 'paused'
                else:
                    state = 'unknown'
                    code, _ = smtp.data(raw)
                    state = 'accepted' if code == 250 else 'rejected'
        if state == 'connection_failed':
            state = 'rejected'
    except smtplib.SMTPResponseException as error:
        state, code = 'rejected', error.smtp_code
    except (OSError,smtplib.SMTPException):
        pass
    finally:
        if smtp:
            try:
                smtp.close()
            except OSError:
                pass

    return state, code

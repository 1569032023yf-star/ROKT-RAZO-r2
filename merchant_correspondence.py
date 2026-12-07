"""Merchant view of authorized-send receipts and verified IMAP replies."""

from contextlib import closing
from datetime import datetime, timedelta
from email import policy
from email.parser import BytesParser
from email.utils import parseaddr
import imaplib
import ssl

from development.local_dashboard_v3_candidate import template_qa, templates
from inventory_source.mail_account import PROFILE
from merchant_workspace import archive_id


def _outbound(mail, merchant_id):
    with closing(mail.connect()) as db:
        if archive_id(merchant_id):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_merchant_lead_links'").fetchone():
                return []
            link = 'SELECT lead_id FROM dashboard_merchant_lead_links WHERE merchant_key=?'
        else:
            link = 'SELECT linked_lead_id FROM lead_discovery_results WHERE id=?'
        return [dict(row) for row in db.execute(f'''
            SELECT s.id,s.lead_id,s.email,s.subject,s.sent_at,s.message_id,
                   (SELECT count(*) FROM send_log receipt
                    WHERE receipt.status='sent' AND receipt.message_id=s.message_id) message_id_count,
                   coalesce(nullif(p.rendered_text_body,''),p.body_text,'') body
            FROM send_log s
            LEFT JOIN final_send_plan p ON p.id=s.plan_entry_id AND p.lead_id=s.lead_id
                 AND lower(p.recipient_email)=lower(s.email)
            WHERE s.lead_id=({link}) AND s.status='sent'
            ORDER BY s.sent_at DESC,s.id DESC
        ''',(merchant_id,))]


def _store(mail):
    db = templates._connect(mail.store)
    db.execute('''CREATE TABLE IF NOT EXISTS merchant_mail_replies(
        reply_id TEXT PRIMARY KEY, send_log_id INTEGER NOT NULL,
        original_message_id TEXT NOT NULL, thread_id TEXT NOT NULL,
        sender TEXT NOT NULL, subject TEXT NOT NULL, received_at TEXT NOT NULL,
        body TEXT NOT NULL)''')
    return db


def read(mail, merchant_id, records=None):
    records = _outbound(mail,merchant_id) if records is None else records
    if not records:
        return {'messages':[], 'mail_status':'暂无正式发信记录'}
    with closing(_store(mail)) as db:
        for row in records:
            row['replies'] = [dict(reply) for reply in db.execute('''
                SELECT reply_id,sender,subject,received_at,body FROM merchant_mail_replies
                WHERE send_log_id=? AND original_message_id=? ORDER BY received_at,reply_id
            ''',(row['id'],row['message_id']))]
    status = '已收到回复' if any(row['replies'] for row in records) else '已发送，等待回复'
    return {'messages':records,'mail_status':status}


def _since(value):
    stamp = datetime.fromisoformat(value) - timedelta(days=1)
    return stamp.strftime('%d-%b-%Y')


def _aliases(imap, records, sender):
    aliases = {}
    for row in records:
        original = row['message_id']
        aliases[original] = row
        verified_alias = row.get('server_message_id') or ''
        if template_qa._tencent_alias(original,verified_alias):
            aliases[verified_alias] = row
            continue
        if verified_alias==original:
            continue
        for header in template_qa._matching_headers(
                imap,'"Sent Messages"','TO',row['email'],'SINCE',_since(row['sent_at']),address=True):
            candidate = str(header['Message-ID'])
            if (template_qa._tencent_alias(original,candidate)
                    and parseaddr(str(header['From']))[1].casefold()==sender.casefold()
                    and parseaddr(str(header['To']))[1].casefold()==row['email'].casefold()
                    and str(header['Subject'])==row['subject']):
                aliases[candidate] = row
                break
    return aliases


def _plain_reply(imap, uid):
    status, parts = imap.uid('FETCH',uid,'(BODY.PEEK[]<0.65536>)')
    if status != 'OK':
        return ''
    raw = next((part[1] for part in parts if isinstance(part,tuple)),b'')
    message = BytesParser(policy=policy.default).parsebytes(raw)
    body = message.get_body(preferencelist=('plain',))
    if body is None:
        return ''
    try:
        return body.get_content(errors='replace')[:12000]
    except (LookupError, UnicodeError, ValueError):
        return ''


def refresh(mail, merchant_id, settings, records=None):
    records = _outbound(mail,merchant_id) if records is None else records
    if not records:
        return read(mail,merchant_id,records)
    profile_keys = ('BD_IMAP_HOST','BD_IMAP_PORT','BD_IMAP_SSL','BD_IMAP_USER')
    if (any(settings.get(key)!=PROFILE[key] for key in profile_keys)
            or not settings.get('BD_IMAP_PASS')):
        raise ValueError('企业邮箱 IMAP 尚未通过本机配置。')
    searchable = [row for row in records if row['message_id_count']==1
                  and template_qa.MESSAGE_ID.fullmatch(row['message_id'] or '')
                  and template_qa.MAILBOX.fullmatch(row['email'] or '') and row['sent_at']]
    if not searchable:
        return read(mail,merchant_id,records)
    # Associate using reply headers. Address and subject alone cannot identify a conversation.
    matches = {}
    imap = None
    try:
        imap = imaplib.IMAP4_SSL(settings['BD_IMAP_HOST'],993,timeout=10,ssl_context=ssl.create_default_context())
        imap.login(settings['BD_IMAP_USER'],settings['BD_IMAP_PASS'])
        aliases = _aliases(imap,searchable,settings['BD_IMAP_USER'])
        for recipient in {row['email'].casefold() for row in searchable}:
            sent_since = _since(min(row['sent_at'] for row in searchable if row['email'].casefold()==recipient))
            for uid, header in template_qa._matching_headers(
                    imap,'INBOX','FROM',recipient,'SINCE',sent_since,address=True,with_uid=True):
                reply_id = str(header['Message-ID'])
                if (not template_qa.MESSAGE_ID.fullmatch(reply_id) or reply_id in aliases
                        or parseaddr(str(header['From']))[1].casefold()!=recipient
                        or str(header['Auto-Submitted'] or 'no').lower()!='no'):
                    continue
                direct = template_qa.MESSAGE_ID.findall(str(header['In-Reply-To']))
                references = direct or template_qa.MESSAGE_ID.findall(str(header['References']))[-1:]
                if len(references)!=1 or references[0] not in aliases:
                    continue
                row = aliases[references[0]]
                if row['email'].casefold()!=recipient:
                    continue
                matches[reply_id] = (reply_id,row['id'],row['message_id'],references[0],recipient,
                                     str(header['Subject'] or ''),str(header['Date'] or ''),_plain_reply(imap,uid))
    except (OSError, imaplib.IMAP4.error) as error:
        raise ValueError('邮箱暂时无法核对回复（'+type(error).__name__+'）。') from None
    finally:
        if imap is not None:
            try:
                imap.shutdown()
            except OSError:
                pass
    with closing(_store(mail)) as db, db:
        db.executemany('INSERT OR IGNORE INTO merchant_mail_replies VALUES(?,?,?,?,?,?,?,?)',matches.values())
    return read(mail,merchant_id,records)

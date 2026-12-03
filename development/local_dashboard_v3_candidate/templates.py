"""Local template drafts and immutable versions. No production or send authority."""
import base64
import binascii
from contextlib import closing
import hashlib
import html as html_module
import json
import re
import sqlite3
from datetime import datetime, timezone
from email.message import EmailMessage
from email import policy
from email.utils import format_datetime, make_msgid

TEMPLATE_ID = 'rokt-local-main'
MAX_IMAGE = 2_000_000
CID_PATTERN = re.compile(r'cid:([0-9a-f]{64})@rokt-local', re.I)
VARIABLES = re.compile(r'\{\{\s*([a-zA-Z_][a-zA-Z_0-9]*)\s*\}\}')
EXAMPLES = {'merchant_name': 'Example Toy Store', 'contact_name': 'Alex', 'product_name': 'ROKT & RAZO'}


class VersionConflict(Exception):
    pass


def _connect(store):
    store.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(store / 'template_workspace.sqlite3'), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.executescript('''
      CREATE TABLE IF NOT EXISTS template_versions (
        template_id TEXT NOT NULL, version INTEGER NOT NULL, created_at TEXT NOT NULL,
        subject TEXT NOT NULL, html TEXT NOT NULL, text_body TEXT NOT NULL,
        asset_ids TEXT NOT NULL, PRIMARY KEY(template_id, version));
      CREATE TABLE IF NOT EXISTS template_assets (
        asset_id TEXT PRIMARY KEY, mime TEXT NOT NULL, bytes BLOB NOT NULL, created_at TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS template_publication (
        template_id TEXT PRIMARY KEY, version INTEGER NOT NULL, published_at TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS template_dry_runs (
        message_id TEXT PRIMARY KEY, snapshot TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS template_qa_runs (
        message_id TEXT PRIMARY KEY, template_version INTEGER NOT NULL, recipient TEXT NOT NULL,
        snapshot TEXT NOT NULL, state TEXT NOT NULL, smtp_code INTEGER, updated_at TEXT NOT NULL,
        UNIQUE(template_version,recipient));
      CREATE TABLE IF NOT EXISTS template_qa_delivery (
        message_id TEXT PRIMARY KEY, checked_at TEXT NOT NULL,
        sent_confirmed INTEGER NOT NULL, reply_message_id TEXT, reply_subject TEXT);
      CREATE TABLE IF NOT EXISTS template_qa_sent_ids (
        message_id TEXT PRIMARY KEY, server_message_id TEXT NOT NULL);
    ''')
    return conn


def _now():
    return datetime.now(timezone.utc).isoformat()


def _version(row):
    return {'template_id': row['template_id'], 'version': row['version'],
            'created_at': row['created_at'], 'subject': row['subject'], 'html': row['html'],
            'text': row['text_body'], 'asset_ids': json.loads(row['asset_ids'])}


def read(store):
    with closing(_connect(store)) as conn:
        rows = conn.execute('SELECT * FROM template_versions WHERE template_id=? ORDER BY version DESC',
                            (TEMPLATE_ID,)).fetchall()
        publication = conn.execute('SELECT version,published_at FROM template_publication WHERE template_id=?',
                                   (TEMPLATE_ID,)).fetchone()
    return {'template_id': TEMPLATE_ID, 'versions': [_version(r) for r in rows],
            'published': dict(publication) if publication else None,
            'production_published': False}


def save(store, value):
    if set(value) != {'revision', 'subject', 'html', 'text'} or type(value['revision']) is not int:
        raise ValueError('invalid template')
    if any(not isinstance(value[k], str) for k in ('subject', 'html', 'text')):
        raise ValueError('invalid fields')
    if len(value['subject']) > 998 or any(c in value['subject'] for c in '\r\n'):
        raise ValueError('invalid subject')
    if len(value['html'].encode('utf-8')) > 150000 or len(value['text'].encode('utf-8')) > 150000:
        raise ValueError('template too large')
    assets = sorted(set(x.lower() for x in CID_PATTERN.findall(value['html'])))
    conn = _connect(store)
    try:
        conn.execute('BEGIN IMMEDIATE')
        current = conn.execute('SELECT COALESCE(MAX(version),0) FROM template_versions WHERE template_id=?',
                               (TEMPLATE_ID,)).fetchone()[0]
        if current != value['revision']:
            raise VersionConflict('模板已在其他页面修改，请刷新并比较后再保存。')
        for asset in assets:
            if not conn.execute('SELECT 1 FROM template_assets WHERE asset_id=?', (asset,)).fetchone():
                raise ValueError('missing image')
        new_version = current + 1
        conn.execute('INSERT INTO template_versions VALUES(?,?,?,?,?,?,?)',
                     (TEMPLATE_ID, new_version, _now(), value['subject'], value['html'],
                      value['text'], json.dumps(assets)))
        conn.commit()
        row = conn.execute('SELECT * FROM template_versions WHERE template_id=? AND version=?',
                           (TEMPLATE_ID, new_version)).fetchone()
        return {'version': _version(row), 'production_published': False}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def save_asset(store, value):
    if set(value) != {'data'} or not isinstance(value['data'], str):
        raise ValueError('invalid image')
    try:
        raw = base64.b64decode(value['data'], validate=True)
    except (ValueError, binascii.Error):
        raise ValueError('invalid image') from None
    if not raw or len(raw) > MAX_IMAGE:
        raise ValueError('image size')
    if raw.startswith(b'\x89PNG\r\n\x1a\n'):
        mime = 'image/png'
    elif raw.startswith(b'\xff\xd8\xff'):
        mime = 'image/jpeg'
    elif raw.startswith((b'GIF87a', b'GIF89a')):
        mime = 'image/gif'
    elif raw.startswith(b'RIFF') and raw[8:12] == b'WEBP':
        mime = 'image/webp'
    else:
        raise ValueError('unsupported image')
    asset_id = hashlib.sha256(raw).hexdigest()
    with closing(_connect(store)) as conn, conn:
        conn.execute('INSERT OR IGNORE INTO template_assets VALUES(?,?,?,?)', (asset_id, mime, raw, _now()))
    return {'asset_id': asset_id, 'cid': f'cid:{asset_id}@rokt-local', 'mime': mime,
            'size': len(raw), 'production_published': False}


def asset(store, asset_id):
    if not re.fullmatch(r'[0-9a-f]{64}', asset_id):
        raise ValueError('invalid asset id')
    with closing(_connect(store)) as conn:
        row = conn.execute('SELECT mime, bytes FROM template_assets WHERE asset_id=?', (asset_id,)).fetchone()
    if not row:
        raise ValueError('asset not found')
    if hashlib.sha256(row['bytes']).hexdigest() != asset_id:
        raise ValueError('asset content does not match its version')
    return {'asset_id': asset_id, 'mime': row['mime'], 'data': base64.b64encode(row['bytes']).decode('ascii')}


def render(store, version, variables):
    if type(version) is not int or version < 1:
        raise ValueError('invalid template version')
    def substitute(value, *, html=False):
        def replace(match):
            key = match.group(1)
            if key not in EXAMPLES or not variables.get(key):
                raise ValueError('请填写邮件变量 ' + key)
            return html_module.escape(variables[key], quote=True) if html else variables[key]
        if '{{' in VARIABLES.sub('',value) or '}}' in VARIABLES.sub('',value):
            raise ValueError('invalid template variable')
        return VARIABLES.sub(replace, value)
    with closing(_connect(store)) as conn:
        row = conn.execute('SELECT * FROM template_versions WHERE template_id=? AND version=?',
                           (TEMPLATE_ID, version)).fetchone()
        if row is None:
            raise ValueError('unknown template version')
        subject = substitute(row['subject'])
        body = substitute(row['text_body'])
        html = substitute(row['html'], html=True)
        if not subject.strip() or not body.strip() or not html.strip():
            raise ValueError('subject, HTML and text are required')
        if any(c in subject for c in '\r\n'):
            raise ValueError('invalid subject')
        ids = sorted(set(x.lower() for x in CID_PATTERN.findall(html)))
        if ids != sorted(json.loads(row['asset_ids'])):
            raise ValueError('image snapshot mismatch')
        if len(ids) > 10:
            raise ValueError('too many sample images')
        images = []
        for asset_id in ids:
            image = conn.execute('SELECT mime,bytes FROM template_assets WHERE asset_id=?', (asset_id,)).fetchone()
            if image is None or hashlib.sha256(image['bytes']).hexdigest() != asset_id:
                raise ValueError('image unavailable or changed')
            if image['mime'] not in ('image/png', 'image/jpeg', 'image/gif', 'image/webp'):
                raise ValueError('invalid image type')
            images.append((asset_id, image['mime'], image['bytes']))
    return {'template_id':TEMPLATE_ID, 'version':version, 'generated_at':_now(), 'asset_ids':ids,
            'subject':subject, 'body':body, 'html':html}, images


def publish(store, value):
    if set(value) != {'version','expected'} or type(value['version']) is not int or (
            value['expected'] is not None and type(value['expected']) is not int):
        raise ValueError('请选择已保存的模板版本')
    version = value['version']
    render(store, version, EXAMPLES)
    with closing(_connect(store)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        current = conn.execute('SELECT version,published_at FROM template_publication WHERE template_id=?',
                               (TEMPLATE_ID,)).fetchone()
        if current and current['version'] == version:
            return dict(current)
        if (current['version'] if current else None) != value['expected']:
            raise VersionConflict('使用中的模板版本已改变，请重新读取后发布。')
        at = _now()
        conn.execute('INSERT OR REPLACE INTO template_publication VALUES(?,?,?)', (TEMPLATE_ID,version,at))
    return {'version':version, 'published_at':at}


def mime_message(snapshot, images, *, sender=None, recipient=None, message_id=None, sent_at=None):
    # Keep the long Content-ID on one header line so mail clients can resolve it.
    message = EmailMessage(policy=policy.SMTP.clone(max_line_length=120))
    message['Subject'] = snapshot['subject']
    message['Date'] = format_datetime(datetime.fromisoformat(sent_at or snapshot['generated_at']))
    message['Message-ID'] = message_id or make_msgid(domain=sender.split('@')[1] if sender else 'rokt-local.invalid')
    if sender:
        message['From'], message['To'] = sender, recipient
    else:
        message['X-ROKT-Sample-Only'] = 'Local preview - not authorized for sending'
    message.set_content(snapshot['body'])
    message.add_alternative(snapshot['html'], subtype='html')
    html_part = message.get_payload()[-1]
    for asset_id, mime, raw in images:
        html_part.add_related(raw, maintype='image', subtype=mime.split('/')[1],
                              cid=f'<{asset_id}@rokt-local>', disposition='inline')
    raw = message.as_bytes()
    return {**snapshot,'message_id':str(message['Message-ID']),'sha256':hashlib.sha256(raw).hexdigest()}, raw


def sample_message(store, version):
    """Save an unaddressed MIME dry-run snapshot."""
    snapshot, raw = mime_message(*render(store, version, EXAMPLES))
    with closing(_connect(store)) as conn, conn:
        conn.execute('INSERT INTO template_dry_runs VALUES(?,?)',
                     (snapshot['message_id'],json.dumps(snapshot,ensure_ascii=False)))
    return {**snapshot,
            'data': base64.b64encode(raw).decode('ascii'), 'sample_only': True,
            'production_published': False, 'send_authorized': False}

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
from uuid import uuid4
from inventory_source.timezone_resolver import SPLIT_TZ_STATES, STATE_DEFAULT_TZ

TEMPLATE_ID = 'rokt-local-main'
MAX_IMAGE = 2_000_000
CID_PATTERN = re.compile(r'cid:([0-9a-f]{64})@rokt-local', re.I)
VARIABLES = re.compile(r'\{\{\s*([a-zA-Z_][a-zA-Z_0-9]*)\s*\}\}')
EXAMPLES = {'merchant_name': 'Example Toy Store', 'contact_name': 'Alex', 'product_name': 'ROKT & RAZO'}
BODY_PLACEHOLDER = re.compile(r'\bREPLACE_WITH_[A-Z0-9_]+\b', re.I)
LEGACY_MAILING_ADDRESS = re.compile(r'\bREPLACE_WITH_VERIFIED_COMPANY_MAILING_ADDRESS\b', re.I)
US_STATES = frozenset(STATE_DEFAULT_TZ) | SPLIT_TZ_STATES | {'DC'}
MAILING_ADDRESS_REQUIRED = '公司真实邮寄地址尚未配置，无法安排美国客户商业邮件。请到「我的邮件模板」设置公司邮寄地址。'


def mailing_address(store):
    path = store / 'template_workspace.sqlite3' if store is not None else None
    if path is None or not path.is_file():
        return _mailing_address_record(None, None)
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as conn:
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name IN "
            "('company_mailing_address','company_mailing_address_details')")}
        row = conn.execute('SELECT address FROM company_mailing_address WHERE id=1').fetchone() if 'company_mailing_address' in tables else None
        details = conn.execute('SELECT source_address, region_label FROM company_mailing_address_details WHERE id=1').fetchone() if row and 'company_mailing_address_details' in tables else None
    return _mailing_address_record(row, details)


def _mailing_address_record(row, details):
    return {'configured': bool(row), 'address': row[0] if row else '',
            'source_address': details[0] if details else '', 'region_label': details[1] if details else ''}


def save_mailing_address(store, value):
    if (not {'address', 'confirmed'} <= set(value) <= {'address', 'confirmed', 'source_address', 'region_label'}
            or not isinstance(value['address'], str) or value['confirmed'] is not True):
        raise ValueError('请确认填写的地址是真实、有效、可合法使用的实体邮寄地址，或确认清除现有地址。')
    address = '\n'.join(line.strip() for line in value['address'].strip().splitlines() if line.strip())
    if address and (len(address) > 500 or not any(char.isalnum() for char in address)
                    or re.fullmatch(r'[^\s@]+@[^\s@]+',address) or re.search(r'\b(?:https?://|mailto:)',address,re.I)
                    or BODY_PLACEHOLDER.search(address) or '{{' in address or '}}' in address
                    or any(not char.isprintable() and char != '\n' for char in address)):
        raise ValueError('请填写完整的公司邮寄地址和所在国家或地区，最多 500 个字符。')
    source = value.get('source_address', '')
    label = value.get('region_label', '')
    if (not isinstance(source, str) or len(source) > 500 or BODY_PLACEHOLDER.search(source)
            or any(not char.isprintable() and char not in '\r\n' for char in source)):
        raise ValueError('中文原始地址最多 500 个字符，请填写实际地址。')
    if not isinstance(label, str) or len(label.strip()) > 24 or not re.fullmatch(r'(?:[A-Z0-9]+(?:[.-][A-Z0-9]+)*)?', label.strip()):
        raise ValueError('地区标识请使用最多 24 个大写字母、数字及分隔符，例如 CN.SZ。')
    source, label = source.strip(), label.strip()
    if address and ((label and address.upper() == label) or re.fullmatch(r'[A-Z]{2}[.-][A-Z0-9]+', address.upper())):
        raise ValueError('请填写完整邮寄地址，地区标识不能替代邮寄地址。')
    with closing(_connect(store)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        previous = conn.execute('SELECT address FROM company_mailing_address WHERE id=1').fetchone()
        if address:
            conn.execute('INSERT OR REPLACE INTO company_mailing_address VALUES(1,?)', (address,))
            if previous and previous[0] == address:
                details = conn.execute('SELECT source_address, region_label FROM company_mailing_address_details WHERE id=1').fetchone()
                if details:
                    source = source if 'source_address' in value else details[0]
                    label = label if 'region_label' in value else details[1]
            conn.execute('INSERT OR REPLACE INTO company_mailing_address_details VALUES(1,?,?)', (source,label))
        else:
            conn.execute('DELETE FROM company_mailing_address WHERE id=1')
            conn.execute('DELETE FROM company_mailing_address_details WHERE id=1')
    return _mailing_address_record((address,) if address else None, (source,label) if address else None)


def customer_region(location):
    country = (location.get('country') or '').strip().upper()
    if country:
        return 'US' if country in ('US', 'USA', 'UNITED STATES', 'UNITED STATES OF AMERICA') else country
    # Older records in this US-only workspace stored the postal state but no country.
    return 'US' if (location.get('state') or '').strip().upper() in US_STATES else ''


def _display_mailing_address(settings):
    return '\n'.join(filter(None, (settings['region_label'], settings['address']))) if settings['configured'] else ''


def _mailing_footer(address):
    lines = '<br>'.join(html_module.escape(line) for line in address.splitlines())
    return '\n\nCompany mailing address:\n'+address, '<p>Company mailing address:<br>'+lines+'</p>'


def freeze_customer_address(store, entry, location):
    region = customer_region(location)
    entry = {**entry, 'recipient_region': region}
    if region != 'US':
        return entry
    address = _display_mailing_address(mailing_address(store))
    if not address:
        return entry
    text, html = _mailing_footer(address)
    body_end = re.search(r'</body\s*>', entry['html'], re.I)
    index = body_end.start() if body_end else len(entry['html'])
    return {**entry, 'body': entry['body'].rstrip()+text,
            'html': entry['html'][:index]+html+entry['html'][index:],
            'mailing_address_sha256': hashlib.sha256(address.encode()).hexdigest()}


def require_customer_address(store, entry, region):
    if region != 'US':
        raise ValueError('该商家所在地的商业邮件规则尚未配置或地区未确认，暂时无法安排发送。')
    address = _display_mailing_address(mailing_address(store))
    if not address:
        raise ValueError(MAILING_ADDRESS_REQUIRED)
    text, html = _mailing_footer(address)
    if (entry.get('recipient_region') != region
            or entry.get('mailing_address_sha256') != hashlib.sha256(address.encode()).hexdigest()
            or not entry['body'].endswith(text) or html not in entry['html']):
        raise ValueError('此邮件快照没有当前已确认的公司邮寄地址。请重新生成预览并确认安排。')


def require_customer_body(entry):
    html = entry.get('html', '')
    visible = html_module.unescape(re.sub(r'<[^>]*>', '', html))
    content = '\n'.join((entry.get('body', ''), html_module.unescape(html), visible))
    markers = {marker.upper() for marker in BODY_PLACEHOLDER.findall(content)}
    if any(marker.endswith('_ADDRESS') for marker in markers):
        raise ValueError('邮件正文仍有地址占位符，请在 HTML 和纯文本正文中填写公司实际邮寄地址，保存新版本后重新生成计划。')
    if markers:
        raise ValueError('邮件正文仍有未填写的占位符，请补全内容，保存新版本后重新生成计划。')
    if VARIABLES.search(content+'\n'+entry.get('subject','')) or re.search(r'\{(?:store_name|merchant_name|contact_name|product_name)\}',content):
        raise ValueError('模板变量还没有替换成实际内容，请在模板中重新插入变量，再生成计划。')


def require_published_snapshot(store, entry):
    path = store / 'template_workspace.sqlite3'
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True)) as conn:
        published = conn.execute('''SELECT 1 FROM template_publication_history
            WHERE template_id=? AND version=?''', (entry['template_id'], entry['version'])).fetchone()
    if not published:
        raise ValueError('原邮件没有可核对的模板发布回执。')


OUTREACH_TYPES = {
    'toy': '玩具店和游戏店', 'book': '书店', 'gift': '礼品店和纪念品店',
    'museum': '博物馆及景点商店', 'retail': '通用零售商',
}


def _types(value):
    if (not isinstance(value,list) or any(not isinstance(key,str) or key not in OUTREACH_TYPES for key in value)
            or len(value)!=len(set(value))):
        raise ValueError('请选择有效的适用商家类型。')
    return [key for key in OUTREACH_TYPES if key in value]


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
      CREATE TABLE IF NOT EXISTS company_mailing_address (
        id INTEGER PRIMARY KEY CHECK(id=1), address TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS company_mailing_address_details (
        id INTEGER PRIMARY KEY CHECK(id=1), source_address TEXT NOT NULL, region_label TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS template_publication (
        template_id TEXT PRIMARY KEY, version INTEGER NOT NULL, published_at TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS template_deleted_versions (
        template_id TEXT NOT NULL, version INTEGER NOT NULL, deleted_at TEXT NOT NULL,
        PRIMARY KEY(template_id, version));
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
      CREATE TABLE IF NOT EXISTS template_catalog (
        template_id TEXT PRIMARY KEY, name TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0);
      CREATE TABLE IF NOT EXISTS template_outreach_types (
        template_id TEXT PRIMARY KEY, types TEXT NOT NULL);
      CREATE TABLE IF NOT EXISTS template_version_sequence (
        id INTEGER PRIMARY KEY CHECK(id=1), high_water INTEGER NOT NULL);
      INSERT OR IGNORE INTO template_version_sequence SELECT 1,coalesce(max(version),0) FROM template_versions;
      CREATE TABLE IF NOT EXISTS template_publication_history (
        template_id TEXT NOT NULL, version INTEGER NOT NULL, PRIMARY KEY(template_id,version));
      INSERT OR IGNORE INTO template_publication_history SELECT template_id,version FROM template_publication;
    ''')
    conn.execute('INSERT OR IGNORE INTO template_catalog VALUES(?,?,0)',(TEMPLATE_ID,'默认邮件模板'))
    conn.commit()
    return conn


def _now():
    return datetime.now(timezone.utc).isoformat()


def _version(row):
    return {'template_id': row['template_id'], 'version': row['version'],
            'created_at': row['created_at'], 'subject': row['subject'], 'html': row['html'],
            'text': row['text_body'], 'asset_ids': json.loads(row['asset_ids'])}


def _catalog(conn):
    rows=conn.execute("""SELECT c.*,p.version,p.published_at,t.types,
        (SELECT max(created_at) FROM template_versions v WHERE v.template_id=c.template_id) AS saved_at
        FROM template_catalog c LEFT JOIN template_publication p USING(template_id)
        LEFT JOIN template_outreach_types t USING(template_id) ORDER BY c.archived,c.name,c.template_id""")
    return [{'template_id':r['template_id'],'name':r['name'],'archived':bool(r['archived']),
             'types':json.loads(r['types'] or '[]'),'saved_at':r['saved_at'],
             'published':{'version':r['version'],'published_at':r['published_at']} if r['version'] else None}
            for r in rows]


def catalog(store):
    with closing(_connect(store)) as conn:
        return _catalog(conn)


def read(store, template_id=TEMPLATE_ID):
    with closing(_connect(store)) as conn:
        conn.execute('BEGIN')
        catalog=_catalog(conn)
        selected=next((item for item in catalog if item['template_id']==template_id),None)
        if selected is None:
            raise ValueError('找不到该邮件模板。')
        rows=conn.execute("""SELECT v.*,
            (SELECT count(*) FROM template_versions n WHERE n.template_id=v.template_id AND n.version<=v.version) AS revision_number
            FROM template_versions v WHERE v.template_id=? AND NOT EXISTS(SELECT 1 FROM template_deleted_versions d
            WHERE d.template_id=v.template_id AND d.version=v.version) ORDER BY v.version DESC""",(template_id,)).fetchall()
        return {**selected,'revision':_revision(conn,template_id),'catalog':catalog,
                'versions':[{**_version(r),'revision_number':r['revision_number']} for r in rows],
                'production_published':False}


def _revision(conn, template_id):
    return conn.execute('SELECT coalesce(max(version),0) FROM template_versions WHERE template_id=?',
                        (template_id,)).fetchone()[0]


def _next_version(conn):
    old=conn.execute('SELECT high_water FROM template_version_sequence WHERE id=1').fetchone()[0]
    highest=conn.execute('SELECT coalesce(max(version),0) FROM template_versions').fetchone()[0]
    version=max(old,highest)+1
    conn.execute('UPDATE template_version_sequence SET high_water=? WHERE id=1',(version,))
    return version


def _record(conn, version):
    return conn.execute('SELECT v.*,c.archived FROM template_versions v JOIN template_catalog c USING(template_id) WHERE version=?',
                        (version,)).fetchone()


def _deleted(conn, version):
    return conn.execute('SELECT 1 FROM template_deleted_versions WHERE version=?',(version,)).fetchone() is not None


def published_version(store, version):
    with closing(_connect(store)) as conn:
        return conn.execute("""SELECT 1 FROM template_publication p JOIN template_catalog c USING(template_id)
            WHERE p.version=? AND c.archived=0""",(version,)).fetchone() is not None


def manage(store, value):
    action=value.get('action')
    template_id=value.get('template_id')
    name=value.get('name')
    if action in ('create','copy','rename'):
        if not isinstance(name,str) or not 1<=len(name.strip())<=80 or any(ord(c)<32 for c in name):
            raise ValueError('请输入 1–80 个字符的模板名称。')
        name=name.strip()
    with closing(_connect(store)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        current=conn.execute('SELECT * FROM template_catalog WHERE template_id=?',(template_id,)).fetchone()
        if not current and action!='create':
            raise ValueError('找不到该邮件模板。')
        if action in ('create','copy','rename') and conn.execute(
                'SELECT 1 FROM template_catalog WHERE name=? COLLATE NOCASE AND template_id<>?',
                (name,template_id if action=='rename' else '')).fetchone():
            raise ValueError('已有同名邮件模板，请使用另一个名称。')
        selected_types=_types(value['types']) if 'types' in value else None
        if action in ('create','copy'):
            source=None
            if action=='copy':
                version=value.get('version')
                source=_record(conn,version)
                if not source or source['template_id']!=template_id or _deleted(conn,version):
                    raise ValueError('请选择要复制的已保存版本。')
            template_id='rokt-local-'+uuid4().hex
            conn.execute('INSERT INTO template_catalog VALUES(?,?,0)',(template_id,name))
            if source and selected_types is None:
                inherited=conn.execute('SELECT types FROM template_outreach_types WHERE template_id=?',
                                       (source['template_id'],)).fetchone()
                selected_types=json.loads(inherited[0]) if inherited else []
            if source:
                conn.execute('INSERT INTO template_versions VALUES(?,?,?,?,?,?,?)',
                    (template_id,_next_version(conn),_now(),source['subject'],source['html'],source['text_body'],source['asset_ids']))
        elif action=='rename':
            conn.execute('UPDATE template_catalog SET name=? WHERE template_id=?',(name,template_id))
        elif action in ('archive','restore'):
            conn.execute('UPDATE template_catalog SET archived=? WHERE template_id=?',(int(action=='archive'),template_id))
        elif action!='types' or selected_types is None:
            raise ValueError('无法识别此模板操作。')
        if selected_types is not None:
            conn.execute('INSERT OR REPLACE INTO template_outreach_types VALUES(?,?)',
                         (template_id,json.dumps(selected_types)))
    return read(store,template_id)


def _impact(conn, version, business_db, *, allow_deleted=False):
    row=_record(conn,version)
    if not row or (_deleted(conn,version) and not allow_deleted):
        raise ValueError('找不到该模板版本，请重新读取。')
    template_id=row['template_id']
    current=conn.execute('SELECT 1 FROM template_publication WHERE template_id=? AND version=?',(template_id,version)).fetchone()
    published=conn.execute('SELECT 1 FROM template_publication_history WHERE template_id=? AND version=?',(template_id,version)).fetchone()
    tests=conn.execute('SELECT count(*) FROM template_qa_runs WHERE template_version=?',(version,)).fetchone()[0]
    tests+=conn.execute("SELECT count(*) FROM template_dry_runs WHERE json_extract(snapshot,'$.version')=?",
                        (version,)).fetchone()[0]
    plans=scheduled=sent=activities=0
    if business_db:
        tables={r[0] for r in business_db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        reference=template_id+'@'+str(version)
        if 'dashboard_mail_preview' in tables:
            matching=business_db.execute("""SELECT DISTINCT p.id FROM dashboard_mail_preview p, json_each(p.entries) e
                WHERE json_extract(e.value,'$.template')=? OR
                (json_extract(e.value,'$.template_id')=? AND json_extract(e.value,'$.version')=?)""",
                (reference,template_id,version)).fetchall()
            plans=len(matching)
        if 'dashboard_mail_dispatch' in tables:
            scheduled=business_db.execute("""SELECT count(*) FROM dashboard_mail_dispatch
                WHERE json_extract(snapshot,'$.template')=? OR
                (json_extract(snapshot,'$.template_id')=? AND json_extract(snapshot,'$.version')=?)""",
                (reference,template_id,version)).fetchone()[0]
        if 'dashboard_outreach' in tables:
            activities=business_db.execute('''SELECT count(*) FROM dashboard_outreach a
                WHERE json_extract(a.rules,'$.version')=? OR EXISTS(
                  SELECT 1 FROM json_each(a.rules,'$.segments') s WHERE json_extract(s.value,'$.version')=?)''',
                (version,version)).fetchone()[0]
        if 'send_log' in tables:
            sent=business_db.execute('SELECT count(*) FROM send_log WHERE template_id=?',(reference,)).fetchone()[0]
    return {'allowed':not (current or published or tests or plans or scheduled or sent or activities),'current':bool(current),
            'published':bool(published),'tests':tests,'plans':plans,'scheduled':scheduled,'sent':sent,'activities':activities}


def delete_impact(store, version, business_db):
    with closing(_connect(store)) as conn:
        return _impact(conn,version,business_db)


def delete_version(store, value, business_db=None):
    version=value.get('version')
    if type(version) is not int or version<1 or value.get('confirmed') is not True:
        raise ValueError('请先核对影响并确认删除草稿。')
    with closing(_connect(store)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if not _impact(conn,version,business_db)['allowed']:
            raise VersionConflict('这个版本已有发布或邮件记录，请保留版本，必要时归档模板。')
        row=_record(conn,version)
        conn.execute('INSERT INTO template_deleted_versions VALUES(?,?,?)',(row['template_id'],version,_now()))
    return {'deleted':version}


def _template_impact(conn, template_id, business_db):
    if business_db is None or not conn.execute('SELECT 1 FROM template_catalog WHERE template_id=?',(template_id,)).fetchone():
        raise ValueError('无法核对该模板或它的邮件记录。')
    versions=conn.execute('SELECT version FROM template_versions WHERE template_id=?',(template_id,)).fetchall()
    impacts=[_impact(conn,row[0],business_db,allow_deleted=True) for row in versions]
    asset_ids={asset_id for row in conn.execute('SELECT asset_ids FROM template_versions WHERE template_id=?',(template_id,))
               for asset_id in json.loads(row[0])}
    return {'allowed':template_id!=TEMPLATE_ID and all(item['allowed'] for item in impacts),
            'versions':len(versions),'images_retained':len(asset_ids),
            **{key:sum(item[key] for item in impacts) for key in ('published','tests','plans','scheduled','sent','activities')}}


def template_delete_impact(store, template_id, business_db):
    with closing(_connect(store)) as conn:
        return _template_impact(conn,template_id,business_db)


def delete_template(store, value, business_db):
    template_id=value.get('template_id')
    if value.get('confirmed') is not True or not isinstance(template_id,str):
        raise ValueError('请先核对影响并确认删除模板。')
    with closing(_connect(store)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if not _template_impact(conn,template_id,business_db)['allowed']:
            raise ValueError('此模板是系统默认模板，或已发布、被邮件记录引用。可在模板列表中归档。')
        for table in ('template_deleted_versions','template_versions','template_outreach_types','template_catalog'):
            conn.execute(f'DELETE FROM {table} WHERE template_id=?',(template_id,))
    return {'deleted_template':template_id}


def save(store, value):
    if set(value)-{'template_id','revision','subject','html','text'} or type(value.get('revision')) is not int:
        raise ValueError('invalid template')
    if any(not isinstance(value.get(k), str) for k in ('subject', 'html', 'text')):
        raise ValueError('invalid fields')
    if len(value['subject']) > 998 or any(c in value['subject'] for c in '\r\n'):
        raise ValueError('invalid subject')
    if len(value['html'].encode('utf-8')) > 150000 or len(value['text'].encode('utf-8')) > 150000:
        raise ValueError('template too large')
    template_id=value.get('template_id',TEMPLATE_ID)
    assets = sorted(set(x.lower() for x in CID_PATTERN.findall(value['html'])))
    conn = _connect(store)
    try:
        conn.execute('BEGIN IMMEDIATE')
        if not conn.execute('SELECT 1 FROM template_catalog WHERE template_id=? AND archived=0',(template_id,)).fetchone():
            raise VersionConflict('模板已归档，请先恢复再编辑。')
        current = _revision(conn,template_id)
        if current != value['revision']:
            raise VersionConflict('模板已在其他页面修改，请刷新并比较后再保存。')
        for asset in assets:
            if not conn.execute('SELECT 1 FROM template_assets WHERE asset_id=?', (asset,)).fetchone():
                raise ValueError('missing image')
        new_version = _next_version(conn)
        conn.execute('INSERT INTO template_versions VALUES(?,?,?,?,?,?,?)',
                     (template_id, new_version, _now(), value['subject'], value['html'],
                      value['text'], json.dumps(assets)))
        conn.commit()
        row = conn.execute('SELECT * FROM template_versions WHERE template_id=? AND version=?',
                           (template_id, new_version)).fetchone()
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


def render(store, version, variables, *, allow_deleted=False):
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
        conn.execute('BEGIN')
        if not allow_deleted and _deleted(conn,version):
            raise ValueError('该模板版本已删除，请选择其他版本。')
        row = _record(conn,version)
        if row is None:
            raise ValueError('unknown template version')
        subject = substitute(row['subject'])
        body = substitute(LEGACY_MAILING_ADDRESS.sub('', row['text_body']))
        html = substitute(LEGACY_MAILING_ADDRESS.sub('', row['html']), html=True)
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
    return {'template_id':row['template_id'], 'version':version, 'generated_at':_now(), 'asset_ids':ids,
            'subject':subject, 'body':body, 'html':html}, images


def publish(store, value):
    if set(value) != {'version','expected'} or type(value['version']) is not int or (
            value['expected'] is not None and type(value['expected']) is not int):
        raise ValueError('请选择已保存的模板版本')
    version = value['version']
    render(store, version, EXAMPLES)
    with closing(_connect(store)) as conn, conn:
        conn.execute('BEGIN IMMEDIATE')
        if _deleted(conn,version):
            raise ValueError('该模板版本已删除，请选择其他版本。')
        row=_record(conn,version)
        if row['archived']:
            raise VersionConflict('模板已归档，请先恢复再发布。')
        template_id=row['template_id']
        current = conn.execute('SELECT version,published_at FROM template_publication WHERE template_id=?',
                               (template_id,)).fetchone()
        if current and current['version'] == version:
            return dict(current)
        if (current['version'] if current else None) != value['expected']:
            raise VersionConflict('使用中的模板版本已改变，请重新读取后发布。')
        at = _now()
        conn.execute('INSERT OR REPLACE INTO template_publication VALUES(?,?,?)', (template_id,version,at))
        conn.execute('INSERT OR IGNORE INTO template_publication_history VALUES(?,?)',(template_id,version))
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

"""Local, versioned supplements to identifiable historical leads; never modifies Inventory."""
from contextlib import closing
from datetime import datetime, timezone
import json
import sqlite3
from urllib.parse import urlsplit

from . import data, places, retained_notes


def _connect(store):
    conn = retained_notes._connect(store)
    conn.execute('''CREATE TABLE IF NOT EXISTS historical_snapshots (
        place_id TEXT NOT NULL, lead_id INTEGER NOT NULL, captured_at TEXT NOT NULL,
        source_json TEXT NOT NULL, PRIMARY KEY(place_id, lead_id))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS historical_annotations (
        place_id TEXT NOT NULL, lead_id INTEGER NOT NULL, revision INTEGER NOT NULL,
        created_at TEXT NOT NULL, website TEXT NOT NULL, email TEXT NOT NULL,
        contact TEXT NOT NULL, note TEXT NOT NULL, evidence TEXT NOT NULL,
        verified INTEGER NOT NULL, PRIMARY KEY(place_id, lead_id, revision))''')
    return conn


def _identity(place_id, lead_id):
    if not isinstance(place_id, str) or type(lead_id) is not int or lead_id < 1:
        raise ValueError('invalid historical identity')
    return places.unambiguous(place_id)


def _source(db, place_id, lead_id):
    place = _identity(place_id, lead_id)
    with data.readonly(db) as conn:
        row = conn.execute('''SELECT id,store_name,city,state,formatted_address,official_website,
            email,contact_form_url,evidence_url,collected_at,status FROM leads WHERE id=?''', (lead_id,)).fetchone()
    if (not row or not row['city'] or not row['state']
            or row['state'].strip().upper() != place['state']
            or places.key(row['city']) != places.key(place['name'])):
        return None
    return dict(row)


def read(store, db, place_id, lead_id):
    _identity(place_id, lead_id)
    with closing(_connect(store)) as conn:
        snapshot = conn.execute('''SELECT captured_at,source_json FROM historical_snapshots
            WHERE place_id=? AND lead_id=?''', (place_id, lead_id)).fetchone()
        versions = [dict(row) for row in conn.execute('''SELECT revision,created_at,website,email,
            contact,note,evidence,verified FROM historical_annotations
            WHERE place_id=? AND lead_id=? ORDER BY revision DESC''', (place_id, lead_id))]
        if snapshot:
            source = json.loads(snapshot['source_json'])
        else:
            source = _source(db, place_id, lead_id)
            if source is None:
                raise ValueError('historical lead and place do not match')
    return {'place_id': place_id, 'lead_id': lead_id, 'source': source,
            'source_captured_at': snapshot['captured_at'] if snapshot else None,
            'versions': versions, 'production_updated': False, 'send_authorized': False}


def latest_for_items(store, place_id, lead_ids):
    """Return only local supplements for the requested historical page."""
    if (not isinstance(lead_ids, list) or len(lead_ids) > 25
            or any(type(item) is not int or item < 1 for item in lead_ids)):
        raise ValueError('invalid historical page identities')
    places.unambiguous(place_id)
    if not lead_ids:
        return {}
    placeholders = ','.join('?' for _ in lead_ids)
    with closing(_connect(store)) as conn:
        rows = conn.execute('''SELECT a.lead_id,a.revision,a.created_at,a.website,a.email,
            a.contact,a.note,a.evidence,a.verified FROM historical_annotations a
            WHERE a.place_id=? AND a.lead_id IN (''' + placeholders + ''')
            AND a.revision=(SELECT max(v.revision) FROM historical_annotations v
                WHERE v.place_id=a.place_id AND v.lead_id=a.lead_id)''', (place_id, *lead_ids)).fetchall()
        return {row['lead_id']: dict(row) for row in rows}


def saved_cities(store):
    """Index only snapshots with local supplements, independent of the source database."""
    with closing(_connect(store)) as conn:
        rows = conn.execute('''SELECT place_id,count(*) AS count FROM historical_snapshots
            GROUP BY place_id ORDER BY place_id''').fetchall()
    items = []
    for row in rows:
        place = places.unambiguous(row['place_id'])
        items.append({'place': place, 'count': row['count']})
    return {'items': items, 'scope': '仅保存过人工补充的历史商家快照；不是城市商家总数。'}


def saved_for_place(store, place_id, page=1, search='', reason=''):
    """Read saved snapshots even when the historical source is unavailable."""
    place = places.unambiguous(place_id)
    if type(page) is not int or not 1 <= page <= 10000:
        raise ValueError('invalid page')
    if not isinstance(search, str) or len(search) > 100 or reason not in {'', 'email', 'website'}:
        raise ValueError('invalid search')
    search = search.strip().casefold()
    with closing(_connect(store)) as conn:
        rows = []
        total = 0
        for row in conn.execute('''SELECT s.lead_id,s.captured_at,s.source_json,a.email AS local_email,
                a.website AS local_website FROM historical_snapshots s
                LEFT JOIN historical_annotations a ON a.place_id=s.place_id AND a.lead_id=s.lead_id
                AND a.revision=(SELECT max(v.revision) FROM historical_annotations v
                    WHERE v.place_id=s.place_id AND v.lead_id=s.lead_id)
                WHERE s.place_id=? ORDER BY s.lead_id''', (place_id,)):
            source = json.loads(row['source_json'])
            if search and search not in str(source.get('store_name') or '').casefold() and search != str(row['lead_id']):
                continue
            if reason == 'email' and str(row['local_email'] or source.get('email') or '').strip():
                continue
            if (reason == 'website' and
                    (data.website_candidate(row['local_website']) == 'candidate' or
                     data.website_candidate(source.get('official_website')) == 'candidate')):
                continue
            if (page - 1) * 25 <= total < page * 25:
                rows.append(row)
            total += 1
    local = latest_for_items(store, place_id, [row['lead_id'] for row in rows])
    items = []
    for row in rows:
        source = json.loads(row['source_json'])
        source['local_annotation'] = local.get(row['lead_id'])
        source['source_captured_at'] = row['captured_at']
        items.append(source)
    return {'items': items, 'total': total, 'page': page, 'page_size': 25,
            'place': place, 'observed_at': data.now(), 'local_available': True,
            'snapshot_only': True}


def save(store, db, value):
    fields = {'place_id', 'lead_id', 'revision', 'website', 'email', 'contact', 'note', 'evidence', 'verified'}
    if (not isinstance(value, dict) or set(value) != fields or type(value['revision']) is not int
            or value['revision'] < 0 or type(value['verified']) is not bool):
        raise ValueError('invalid annotation')
    place_id, lead_id = value['place_id'], value['lead_id']
    _identity(place_id, lead_id)
    limits = {'website': 2000, 'email': 254, 'contact': 1000, 'note': 4000, 'evidence': 2000}
    if any(not isinstance(value[k], str) or len(value[k]) > limit for k, limit in limits.items()):
        raise ValueError('invalid annotation field')
    if value['website'].strip():
        url = urlsplit(value['website'].strip())
        if url.scheme not in ('http', 'https') or not url.hostname or url.username or url.password:
            raise ValueError('invalid website')
    if any(ch in value['email'] for ch in '\r\n'):
        raise ValueError('invalid email')
    with closing(_connect(store)) as conn:
        try:
            conn.execute('BEGIN IMMEDIATE')
            snapshot = conn.execute('''SELECT 1 FROM historical_snapshots
                WHERE place_id=? AND lead_id=?''', (place_id, lead_id)).fetchone()
            if not snapshot:
                source = _source(db, place_id, lead_id)
                if source is None:
                    raise ValueError('historical lead and place do not match')
                conn.execute('INSERT INTO historical_snapshots VALUES(?,?,?,?)',
                    (place_id, lead_id, datetime.now(timezone.utc).isoformat(), json.dumps(source, ensure_ascii=False)))
            current = conn.execute('''SELECT coalesce(max(revision),0) FROM historical_annotations
                WHERE place_id=? AND lead_id=?''', (place_id, lead_id)).fetchone()[0]
            if current != value['revision']:
                raise retained_notes.VersionConflict('此线索在其他页面已有新版本，请重新读取后比较。')
            revision = current + 1
            conn.execute('INSERT INTO historical_annotations VALUES(?,?,?,?,?,?,?,?,?,?)',
                (place_id, lead_id, revision, datetime.now(timezone.utc).isoformat(),
                 *(value[k].strip() for k in ('website', 'email', 'contact', 'note', 'evidence')),
                 int(value['verified'])))
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    return {'revision': revision, 'production_updated': False, 'send_authorized': False}

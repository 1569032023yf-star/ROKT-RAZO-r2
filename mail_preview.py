"""Local plan previews. This module has no mail transport."""
from contextlib import closing
from datetime import datetime, timezone
from html import escape
import json
import re
import sqlite3
from urllib.parse import urlsplit
from uuid import UUID

TEMPLATE = "retail-introduction-preview-v1"


class MailPreview:
    def __init__(self, path, store=None):
        self.path = path
        self.store = store
        if store is not None:
            from development.local_dashboard_v3_candidate import retained_notes
            retained_notes._connect(store).close()
        with closing(self.connect()) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS dashboard_contact(
                    merchant INTEGER PRIMARY KEY, email TEXT, website TEXT, notes TEXT, version INTEGER);
                CREATE TABLE IF NOT EXISTS merchant_wecom(
                    merchant INTEGER PRIMARY KEY, contact TEXT NOT NULL, stage TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS dashboard_mail_preview(
                    id TEXT PRIMARY KEY, selection TEXT NOT NULL, entries TEXT NOT NULL,
                    created TEXT DEFAULT CURRENT_TIMESTAMP);
            """)

    def connect(self):
        db = sqlite3.connect(self.path)
        db.row_factory = sqlite3.Row
        if self.store is not None:
            db.execute("ATTACH DATABASE ? AS retained",(str(self.store / 'retained_notes.sqlite3'),))
        return db

    @staticmethod
    def contact(db, merchant):
        map_status = "COALESCE((SELECT 'location_review' FROM dashboard_map_members m WHERE m.merchant_id=r.id AND m.validation_status='location_review' LIMIT 1),r.validation_status)" if db.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_map_members'").fetchone() else "r.validation_status"
        row = db.execute(f"""SELECT r.id,r.business_name,q.city,q.state,r.active_city_id,r.phone,r.formatted_address,{map_status} validation_status,r.rejection_reason,r.provider,coalesce(c.email,'') email,
            coalesce(c.website,r.website,'') website,coalesce(c.notes,'') notes,
            coalesce(w.contact,'') wecom,coalesce(w.stage,'未登记') stage,coalesce(c.version,0) version FROM lead_discovery_results r
            JOIN retail_city_queue q ON q.id=r.active_city_id
            LEFT JOIN dashboard_contact c ON c.merchant=r.id LEFT JOIN merchant_wecom w ON w.merchant=r.id WHERE r.id=?""",(merchant,)).fetchone()
        if row is None:
            raise ValueError("找不到商家")
        value={**dict(row),'social':'','contact_name':'','verified':False}
        if any(r[1]=='retained' for r in db.execute('PRAGMA database_list')):
            note=db.execute("SELECT * FROM retained.annotations WHERE city_id=? AND discovery_id=? ORDER BY revision DESC LIMIT 1",(row['active_city_id'],merchant)).fetchone()
            if note:
                value.update(email=note['email'],website=note['website'],notes=note['note'],contact_name=note['contact'],verified=bool(note['verified']))
                value['version']+=note['revision']
                detail=db.execute("SELECT phone,social FROM retained.workbench_contact_details WHERE city_id=? AND discovery_id=? AND revision<=? ORDER BY revision DESC LIMIT 1",
                                  (row['active_city_id'],merchant,note['revision'])).fetchone()
                if detail:
                    value.update(dict(detail))
        return value

    def merge_contacts(self, rows):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            return [{**row,**self.contact(db,row['id'])} for row in rows]

    def get(self, merchant):
        with closing(self.connect()) as db:
            result=self.contact(db, merchant)
            if self.store is not None:
                rows=db.execute("""SELECT a.created_at at,a.revision,a.website,a.email,a.contact,a.note,a.verified,d.phone,d.social
                    FROM retained.annotations a LEFT JOIN retained.workbench_contact_details d USING(city_id,discovery_id,revision)
                    WHERE a.city_id=? AND a.discovery_id=? ORDER BY a.revision DESC""",(result['active_city_id'],merchant))
                result['contact_versions']=[dict(row) for row in rows]
            return result

    def save(self, data):
        base={'id','version','email','website','notes'}
        extended={'wecom','stage','social','phone','verified'}
        if set(data) not in (base, base | {'wecom','stage'}, base | extended, base | extended | {'contact_name'}) or type(data['id']) is not int or type(data['version']) is not int:
            raise ValueError("联系资料格式无效")
        if extended <= set(data):
            from merchant_workspace import checked_fields
            data={**data,**checked_fields(data,set(data)-{'id','version'})}
        if not all(isinstance(data[k],str) for k in ('email','website','notes')):
            raise ValueError("联系方式须为文本")
        email, website, notes = (data[k].strip() for k in ('email','website','notes'))
        if email and (len(email)>254 or not re.fullmatch(r'[^\s@<>,;]+@[^\s@<>,;]+\.[^\s@<>,;]+',email)):
            raise ValueError("请输入单个有效邮箱地址")
        if website and (urlsplit(website).scheme not in ('http','https') or not urlsplit(website).hostname):
            raise ValueError("官网需包含有效的 http 或 https 地址")
        if len(website)>2048 or len(notes)>4000:
            raise ValueError("官网或备注过长")
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = self.contact(db,data['id'])
            if old['version'] != data['version']:
                raise ValueError("资料已更新，请重新打开后再保存")
            db.execute("INSERT OR REPLACE INTO dashboard_contact VALUES(?,?,?,?,?)",
                       (old['id'],email,website,notes,old['version']+1))
            if 'wecom' in data:
                if not isinstance(data['wecom'],str) or len(data['wecom'])>200 or data['stage'] not in ('未登记','待联系','跟进中','已结束'):
                    raise ValueError("企微跟进资料无效")
                db.execute("INSERT OR REPLACE INTO merchant_wecom VALUES(?,?,?)",
                           (old['id'],data['wecom'].strip(),data['stage']))
            if self.store is not None:
                from development.local_dashboard_v3_candidate import retained_notes
                source=db.execute("SELECT * FROM lead_discovery_results WHERE id=?",(old['id'],)).fetchone()
                city_id=source['active_city_id']
                previous=db.execute("SELECT * FROM retained.annotations WHERE city_id=? AND discovery_id=? ORDER BY revision DESC LIMIT 1",(city_id,old['id'])).fetchone()
                revision=previous['revision']+1 if previous else 1
                snapshot=retained_notes._snapshot(db,source)
                db.execute("INSERT OR IGNORE INTO retained.source_snapshots VALUES(?,?,datetime('now'),?)",
                           (city_id,old['id'],json.dumps(snapshot)))
                db.execute("INSERT INTO retained.annotations VALUES(?,?,?,datetime('now'),?,?,?,?,?,?)",
                    (city_id,old['id'],revision,website,email,data.get('contact_name',old['contact_name']),
                     notes,previous['evidence'] if previous else '',int(data.get('verified',old['verified']))))
                if 'social' in data:
                    db.execute("INSERT INTO retained.workbench_contact_details VALUES(?,?,?,?,?)",
                               (city_id,old['id'],revision,data['phone'],data['social']))
            return self.contact(db,old['id'])

    def plans(self):
        with closing(self.connect()) as db:
            return [dict(id=r['id'],created=r['created'],entries=json.loads(r['entries']))
                    for r in db.execute("SELECT * FROM dashboard_mail_preview ORDER BY rowid DESC")]

    def create(self, data, *, enrichment=None):
        ids = data.get('merchants')
        key = data.get('id')
        if not isinstance(key,str) or str(UUID(key))!=key or not isinstance(ids,list) or not ids or not all(type(i) is int for i in ids) or len(set(ids))!=len(ids):
            raise ValueError("请选择有效商家")
        from development.local_dashboard_v3_candidate import templates
        requested = data.get('template_version')
        product_name = data.get('product_name','')
        if ((requested is not None and (type(requested) is not int or requested < 0)) or
                not isinstance(product_name,str) or len(product_name) > 150 or
                any(c in product_name for c in '\r\n')):
            raise ValueError("模板版本或产品名称无效")
        selection={'merchants':ids,'template_version':requested,'product_name':product_name}
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            previous=db.execute("SELECT selection FROM dashboard_mail_preview WHERE id=?",(key,)).fetchone()
            if previous:
                if json.loads(previous[0]) not in (ids,selection):
                    raise ValueError("计划编号已使用")
                return {"id":key}
            version=requested
            if version is None and self.store is not None:
                publication=templates.read(self.store)['published']
                version=publication['version'] if publication else None
            entries=[]
            for merchant in ids:
                c=self.contact(db,merchant)
                if enrichment and merchant in enrichment:
                    from merchant_workspace import with_public_contact
                    c=with_public_contact({**c,'enrichment':enrichment[merchant]})
                if not c['email']:
                    raise ValueError(c['business_name']+" 缺少收件邮箱")
                name=c['business_name']
                subject=f"Retail partnership inquiry for {name}"
                body=f"Hello {name} team,\n\nWho is the best person to contact about retail partnerships at your store?\n\nThank you,\nROKT & RAZO"
                snapshot={'template_id':TEMPLATE,'version':1,'generated_at':datetime.now(timezone.utc).isoformat(),
                          'subject':subject,'body':body,'html':'<pre>'+escape(body)+'</pre>', 'asset_ids':[]}
                if version:
                    snapshot,_=templates.render(self.store, version, {'merchant_name':name,
                        'contact_name':c['contact_name'], 'product_name':product_name.strip()})
                entries.append({**snapshot,'merchant_id':merchant,'city':c['city'],'merchant':name,'to':c['email'],
                                'template':snapshot['template_id']+'@'+str(snapshot['version'])})
            db.execute("INSERT INTO dashboard_mail_preview(id,selection,entries) VALUES(?,?,?)",
                       (key,json.dumps(selection),json.dumps(entries)))
            return {"id":key}

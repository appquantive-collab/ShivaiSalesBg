import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.getenv('SHIVAI_DATA_DIR', ROOT / 'data'))

def now():
    return datetime.now(timezone.utc).isoformat()

def uid():
    return secrets.token_hex(12)

def dump(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))

def decode(value, default=None):
    return json.loads(value) if value else default

def connect():
    DATA.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(DATA / 'shivai.db', timeout=20, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys = ON')
    db.execute('PRAGMA busy_timeout = 20000')
    return db

@contextmanager
def transaction():
    db = connect()
    try:
        db.execute('BEGIN IMMEDIATE')
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

def row(db, sql, params=()):
    r = db.execute(sql, params).fetchone()
    return dict(r) if r else None

def rows(db, sql, params=()):
    return [dict(r) for r in db.execute(sql, params).fetchall()]

def audit(db, tenant, actor, action, entity=None, detail=None):
    previous = row(db, 'SELECT digest FROM audit WHERE tenant_id=? ORDER BY seq DESC LIMIT 1', (tenant,))
    event = {'id': uid(), 'tenant_id': tenant, 'actor': actor, 'action': action, 'entity': entity, 'detail': detail or {}, 'at': now(), 'previous': previous['digest'] if previous else ''}
    digest = hashlib.sha256(dump(event).encode()).hexdigest()
    db.execute('INSERT INTO audit(id,tenant_id,actor,action,entity,detail,at,previous,digest) VALUES(?,?,?,?,?,?,?,?,?)',
        (event['id'], tenant, actor, action, entity, dump(event['detail']), event['at'], event['previous'], digest))

def initialize():
    with connect() as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
        CREATE TABLE IF NOT EXISTS tenants(id TEXT PRIMARY KEY,name TEXT NOT NULL,sample INTEGER NOT NULL DEFAULT 0,settings TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL REFERENCES tenants(id),name TEXT NOT NULL,email TEXT UNIQUE NOT NULL,password TEXT NOT NULL,role TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY,user_id TEXT NOT NULL REFERENCES users(id),expires REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS customers(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL REFERENCES tenants(id),name TEXT NOT NULL,email TEXT NOT NULL,contact TEXT NOT NULL,address TEXT NOT NULL DEFAULT '',segment TEXT NOT NULL DEFAULT 'Corporate');
        CREATE TABLE IF NOT EXISTS products(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL REFERENCES tenants(id),sku TEXT NOT NULL,name TEXT NOT NULL,category TEXT NOT NULL,description TEXT NOT NULL,material TEXT NOT NULL,color TEXT NOT NULL,finish TEXT NOT NULL,price INTEGER NOT NULL,stock REAL NOT NULL,allocated REAL NOT NULL DEFAULT 0,supply TEXT NOT NULL DEFAULT 'stock',lead_days INTEGER NOT NULL DEFAULT 0,kind TEXT NOT NULL,bom TEXT,synced_at TEXT NOT NULL,UNIQUE(tenant_id,sku));
        CREATE TABLE IF NOT EXISTS components(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,sku TEXT NOT NULL,name TEXT NOT NULL,stock REAL NOT NULL,allocated REAL NOT NULL DEFAULT 0,unit TEXT NOT NULL DEFAULT 'pcs',UNIQUE(tenant_id,sku));
        CREATE TABLE IF NOT EXISTS rfqs(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL REFERENCES tenants(id),number TEXT NOT NULL,customer_id TEXT NOT NULL REFERENCES customers(id),subject TEXT NOT NULL,body TEXT NOT NULL,status TEXT NOT NULL,owner_id TEXT NOT NULL REFERENCES users(id),received_at TEXT NOT NULL,delivery_date TEXT,source TEXT NOT NULL DEFAULT 'manual',notes TEXT NOT NULL DEFAULT '',UNIQUE(tenant_id,number));
        CREATE TABLE IF NOT EXISTS lines(id TEXT PRIMARY KEY,rfq_id TEXT NOT NULL REFERENCES rfqs(id),position INTEGER NOT NULL,description TEXT NOT NULL,quantity REAL NOT NULL,unit TEXT NOT NULL DEFAULT 'pcs',specs TEXT NOT NULL DEFAULT '{}',source TEXT NOT NULL DEFAULT '{}',product_id TEXT REFERENCES products(id),score INTEGER,differences TEXT NOT NULL DEFAULT '[]',review TEXT NOT NULL DEFAULT 'pending',omitted INTEGER NOT NULL DEFAULT 0,omit_reason TEXT NOT NULL DEFAULT '',discount INTEGER NOT NULL DEFAULT 0,price_override INTEGER);
        CREATE TABLE IF NOT EXISTS quotes(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,rfq_id TEXT NOT NULL REFERENCES rfqs(id),number TEXT NOT NULL,version INTEGER NOT NULL,status TEXT NOT NULL,lines TEXT NOT NULL,totals TEXT NOT NULL,digest TEXT NOT NULL,valid_until TEXT NOT NULL,created_at TEXT NOT NULL,sent_at TEXT,outcome TEXT,UNIQUE(rfq_id,version));
        CREATE TABLE IF NOT EXISTS approvals(id TEXT PRIMARY KEY,quote_id TEXT NOT NULL REFERENCES quotes(id),user_id TEXT NOT NULL REFERENCES users(id),decision TEXT NOT NULL,comment TEXT NOT NULL,digest TEXT NOT NULL,at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS holds(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,quote_id TEXT NOT NULL REFERENCES quotes(id),product_id TEXT NOT NULL REFERENCES products(id),quantity REAL NOT NULL,finished REAL NOT NULL,built REAL NOT NULL,components TEXT NOT NULL,status TEXT NOT NULL,expires TEXT NOT NULL,created_at TEXT NOT NULL,reason TEXT);
        CREATE TABLE IF NOT EXISTS jobs(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,rfq_id TEXT NOT NULL REFERENCES rfqs(id),status TEXT NOT NULL,stage TEXT NOT NULL,attempts INTEGER NOT NULL DEFAULT 0,error TEXT,result TEXT,created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
        CREATE UNIQUE INDEX IF NOT EXISTS one_active_rfq_job ON jobs(rfq_id) WHERE status IN ('queued','running');
        CREATE TABLE IF NOT EXISTS attachments(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,rfq_id TEXT NOT NULL REFERENCES rfqs(id),name TEXT NOT NULL,mime TEXT NOT NULL,path TEXT NOT NULL,sha256 TEXT NOT NULL,pages TEXT NOT NULL DEFAULT '[]');
        CREATE TABLE IF NOT EXISTS audit(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE NOT NULL,tenant_id TEXT NOT NULL,actor TEXT NOT NULL,action TEXT NOT NULL,entity TEXT,detail TEXT NOT NULL,at TEXT NOT NULL,previous TEXT NOT NULL,digest TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS pdf_reviews(quote_id TEXT NOT NULL,user_id TEXT NOT NULL,digest TEXT NOT NULL,at TEXT NOT NULL,PRIMARY KEY(quote_id,user_id));
        CREATE TABLE IF NOT EXISTS outbox(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,quote_id TEXT NOT NULL UNIQUE,recipient TEXT NOT NULL,subject TEXT NOT NULL,status TEXT NOT NULL,message_id TEXT,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS comments(id TEXT PRIMARY KEY,rfq_id TEXT NOT NULL,user_id TEXT NOT NULL,body TEXT NOT NULL,at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS chat(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,user_id TEXT NOT NULL,question TEXT NOT NULL,answer TEXT NOT NULL,tool TEXT NOT NULL,at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS attempts(key TEXT PRIMARY KEY,count INTEGER NOT NULL,reset REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS demo_mailboxes(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,name TEXT NOT NULL,email TEXT NOT NULL,provider TEXT NOT NULL,connected INTEGER NOT NULL DEFAULT 1,synced_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS demo_emails(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,mailbox_id TEXT NOT NULL,rfq_id TEXT,sender TEXT NOT NULL,sender_email TEXT NOT NULL,subject TEXT NOT NULL,body TEXT NOT NULL,received_at TEXT NOT NULL,classification TEXT NOT NULL,is_read INTEGER NOT NULL DEFAULT 0,direction TEXT NOT NULL DEFAULT 'received',status TEXT NOT NULL DEFAULT 'received',approval_digest TEXT,approved_by TEXT);
        CREATE TABLE IF NOT EXISTS demo_employees(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,name TEXT NOT NULL,title TEXT NOT NULL,kind TEXT NOT NULL,stage TEXT NOT NULL,color TEXT NOT NULL,description TEXT NOT NULL,tools TEXT NOT NULL,active INTEGER NOT NULL DEFAULT 1);
        CREATE TABLE IF NOT EXISTS demo_employee_runs(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,employee_id TEXT NOT NULL,rfq_id TEXT,status TEXT NOT NULL,task TEXT NOT NULL,result TEXT NOT NULL,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS demo_operations(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,rfq_id TEXT NOT NULL,status TEXT NOT NULL,stage INTEGER NOT NULL,durations TEXT NOT NULL,started_at REAL NOT NULL,stage_started_at REAL,stage_due_at REAL,job_id TEXT,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS line_discussions(id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,rfq_id TEXT NOT NULL,line_id TEXT NOT NULL,user_id TEXT NOT NULL,request_id TEXT NOT NULL,kind TEXT NOT NULL,body TEXT NOT NULL,employee_stage TEXT NOT NULL,employee_name TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'queued',response TEXT NOT NULL DEFAULT '',result TEXT NOT NULL DEFAULT '{}',created_at TEXT NOT NULL,updated_at TEXT NOT NULL,UNIQUE(tenant_id,line_id,request_id));
        CREATE INDEX IF NOT EXISTS line_discussion_rfq ON line_discussions(tenant_id,rfq_id,created_at);
        CREATE TABLE IF NOT EXISTS demo_auto_replies(source_id TEXT PRIMARY KEY,draft_id TEXT NOT NULL,tenant_id TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS demo_reply_schedules(email_id TEXT PRIMARY KEY,tenant_id TEXT NOT NULL,scheduled_for TEXT NOT NULL,status TEXT NOT NULL DEFAULT 'scheduled',approved_digest TEXT NOT NULL,scheduled_by TEXT NOT NULL,sent_at TEXT);
        CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit BEGIN SELECT RAISE(ABORT,'Audit events are append only'); END;
        CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit BEGIN SELECT RAISE(ABORT,'Audit events are append only'); END;
        ''')
        # Columns added after the first release. SQLite has no ADD COLUMN IF NOT EXISTS.
        existing = {c['name'] for c in db.execute('PRAGMA table_info(demo_employees)').fetchall()}
        if 'custom' not in existing:
            db.execute('ALTER TABLE demo_employees ADD COLUMN custom INTEGER NOT NULL DEFAULT 0')
        if 'created_at' not in existing:
            db.execute('ALTER TABLE demo_employees ADD COLUMN created_at TEXT')

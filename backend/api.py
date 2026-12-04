import asyncio
import hashlib
import io
import os
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field

from . import db as store
from .auth import EDITORS, MANAGERS, ROLES, create_session, current_user, hash_password, public_user, rate_limit, require, verify_password
from .automation import process_job, queue_job
from .db import audit, decode, dump, now, row, rows, transaction, uid
from .documents import extract_pages
from .domain import approve_quote, available, candidate_products, draft_quote, expire_holds, get_rfq, invalidate_quote, latest_quote, rfq_lines, send_sample, submit_quote
from .pdf import render_quote
from .seed import SETTINGS, insert, seed
from .demo import ensure_demo, demo_state, refresh_mock_feed, router as demo_router
from .operations import ensure_operations, snapshot as operation_snapshot, router as operations_router
from .followups import router as followups_router
from .runtime import heartbeat
from .line_discussions import discussion_rows, router as discussion_router

@asynccontextmanager
async def lifespan(app):
    store.initialize()
    seed()
    ensure_demo()
    ensure_operations()
    with transaction() as db:
        db.execute("UPDATE jobs SET status='failed',error='Server restarted. Retry this preparation run.' WHERE status='running'")
    stop=asyncio.Event()
    worker=asyncio.create_task(heartbeat(stop))
    try:yield
    finally:
        stop.set()
        await worker

app = FastAPI(title='ShivAi Sales Automation', docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=6)
app.include_router(demo_router)
app.include_router(operations_router)
app.include_router(followups_router)
app.include_router(discussion_router)

@app.middleware('http')
async def browser_security(request, call_next):
    if request.method in ('POST','PUT','PATCH','DELETE'):
        origin = request.headers.get('origin')
        allowed = {f'http://{request.headers.get("host")}',f'https://{request.headers.get("host")}','http://127.0.0.1:5178','http://localhost:5178'}
        # The deployed demo frontend is trusted by default. An explicitly set
        # environment variable replaces this default, including an empty value.
        configured_origins=os.getenv('SHIVAI_ALLOWED_ORIGINS','https://shivai-sales.vercel.app')
        allowed.update(value.strip().rstrip('/') for value in configured_origins.split(',') if value.strip())
        if origin and origin not in allowed:
            return Response('Origin is not allowed',status_code=403)
    response = await call_next(request)
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['X-Frame-Options'] = 'DENY'
    if request.url.path.startswith('/api'):
        response.headers['Cache-Control'] = 'no-store'
    return response

class Login(BaseModel):
    email: str = Field(min_length=3,max_length=254)
    password: str = Field(min_length=1,max_length=300)

class Signup(Login):
    name: str = Field(min_length=2,max_length=100)
    company: str = Field(min_length=2,max_length=150)

class RfqInput(BaseModel):
    customer_id: str
    subject: str = Field(min_length=3,max_length=300)
    body: str = Field(default='',max_length=100000)
    owner_id: str = ''
    delivery_date: str | None = None
    automate: bool = True

class LineInput(BaseModel):
    description: str = Field(min_length=2,max_length=2000)
    quantity: float = Field(gt=0,le=100000)
    product_id: str | None = None
    unit: str = Field(default='pcs',max_length=20)
    specs: dict[str,str] = {}
    discount: int = Field(default=0,ge=0,le=10000)
    price_override: int | None = Field(default=None,ge=0,le=100000000)
    review: str = 'pending'
    omitted: bool = False
    omit_reason: str = Field(default='',max_length=500)

class DraftInput(BaseModel):
    validity_days: int = Field(default=30,ge=1,le=30)
    delivery: int = Field(default=0,ge=0,le=10000000)
    installation: int = Field(default=0,ge=0,le=10000000)

class ApprovalInput(BaseModel):
    quote_id: str
    decision: str = 'approved'
    comment: str = Field(default='',max_length=2000)

class CommentInput(BaseModel):
    body: str = Field(min_length=1,max_length=4000)

def hidden_holders(value,user):
    if user['role'] == 'sales_executive':
        value['holders'] = [{**h,'customer':'Another customer'} for h in value['holders']]
    return value

def tenant_settings(db,tenant):
    return decode(row(db,'SELECT settings FROM tenants WHERE id=?',(tenant,))['settings'],{})

def rfq_list(db,user):
    params = [user['tenant_id']]
    scope = ''
    if user['role'] == 'sales_executive':
        scope = ' AND r.owner_id=?'
        params.append(user['id'])
    return rows(db,'''SELECT r.*,c.name customer,c.contact contact,c.email customer_email,u.name owner,
        (SELECT COUNT(*) FROM lines WHERE rfq_id=r.id) line_count,
        (SELECT COUNT(*) FROM lines WHERE rfq_id=r.id AND review!='approved' AND omitted=0) pending_lines,
        (SELECT totals FROM quotes WHERE rfq_id=r.id ORDER BY version DESC LIMIT 1) quote_totals,
        (SELECT id FROM quotes WHERE rfq_id=r.id ORDER BY version DESC LIMIT 1) quote_id,
        (SELECT version FROM quotes WHERE rfq_id=r.id ORDER BY version DESC LIMIT 1) quote_version,
        (SELECT status FROM quotes WHERE rfq_id=r.id ORDER BY version DESC LIMIT 1) quote_status
        FROM rfqs r JOIN customers c ON c.id=r.customer_id JOIN users u ON u.id=r.owner_id
        WHERE r.tenant_id=?''' + scope + ' ORDER BY r.received_at DESC LIMIT 500', params)

@app.get('/api/health')
def health():
    return {'status':'ok','service':'shivai-sales','version':'0.1.0'}

@app.post('/api/auth/login')
def login(data: Login, request: Request, response: Response):
    key = (request.client.host if request.client else 'local') + ':' + data.email.lower()
    with transaction() as db:
        rate_limit(db,key)
    with transaction() as db:
        user = row(db,'SELECT * FROM users WHERE email=? AND active=1',(data.email.strip().lower(),))
        if not user or not verify_password(data.password,user['password']):
            raise HTTPException(401,'Email or password is incorrect.')
        create_session(db,user,response)
        db.execute('DELETE FROM attempts WHERE key=?',(key,))
        return {'user':public_user(user)}

@app.post('/api/auth/signup')
def signup(data: Signup,response: Response,request: Request):
    if os.getenv('SHIVAI_ALLOW_SIGNUP','true').lower() != 'true':
        raise HTTPException(403,'Workspace creation is disabled. Contact your administrator.')
    if len(data.password)<10 or not re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$',data.email):
        raise HTTPException(422,'Use a valid email and a password of at least 10 characters.')
    with transaction() as db:
        rate_limit(db,'signup:'+ (request.client.host if request.client else 'local'))
        if row(db,'SELECT id FROM users WHERE email=?',(data.email.lower(),)):
            raise HTTPException(409,'An account with this email already exists.')
        tid, user_id = uid(), uid()
        insert(db,'tenants',{'id':tid,'name':data.company,'sample':0,'settings':dump({**SETTINGS,'company':data.company})})
        user = {'id':user_id,'tenant_id':tid,'name':data.name,'email':data.email.lower(),'role':'administrator'}
        insert(db,'users',{**user,'password':hash_password(data.password)})
        create_session(db,user,response)
        return {'user':user}

@app.post('/api/auth/logout')
def logout(request: Request,response: Response):
    with transaction() as db:
        db.execute('DELETE FROM sessions WHERE hash=?',(hashlib.sha256(request.cookies.get('shivai_session','').encode()).hexdigest(),))
    response.delete_cookie('shivai_session',path='/')
    return {'ok':True}

@app.get('/api/auth/me')
def me(user=Depends(current_user)):
    return user

@app.get('/api/bootstrap')
def bootstrap(tasks: BackgroundTasks,user=Depends(current_user)):
    with transaction() as db:
        expire_holds(db,user['tenant_id'])
        tenant = row(db,'SELECT * FROM tenants WHERE id=?',(user['tenant_id'],))
        refresh_mock_feed(db,tenant)
        tenant = row(db,'SELECT * FROM tenants WHERE id=?',(user['tenant_id'],))
        operations,operation_jobs=operation_snapshot(db,user)
        for operation_job in operation_jobs:tasks.add_task(process_job,operation_job)
        rfqs = rfq_list(db,user)
        for rfq in rfqs:
            rfq['quote_totals'] = decode(rfq['quote_totals'],None)
            rfq.pop('unused',None)
        products = rows(db,'SELECT * FROM products WHERE tenant_id=? ORDER BY name',(user['tenant_id'],))
        for product in products:
            product['availability'] = hidden_holders(available(db,product),user)
            product['bom'] = decode(product['bom'],None)
        jobs = rows(db,'SELECT * FROM jobs WHERE tenant_id=? ORDER BY created_at DESC LIMIT 30',(user['tenant_id'],))
        if user['role']=='sales_executive':
            own={r['id'] for r in rfqs}
            jobs=[j for j in jobs if j['rfq_id'] in own]
        return {**demo_state(db,user),'operations':operations,'user':user,'workspace':{'id':tenant['id'],'name':tenant['name'],'sample':bool(tenant['sample'])},'settings':decode(tenant['settings'],{}),'rfqs':rfqs,'products':products,
            'customers':rows(db,'SELECT * FROM customers WHERE tenant_id=? ORDER BY name',(user['tenant_id'],)),
            'team':rows(db,'SELECT id,name,email,role,active FROM users WHERE tenant_id=? ORDER BY name',(user['tenant_id'],)),
            'jobs':jobs,'integrations':{'focus':{'connected':bool(tenant['sample']) and decode(tenant['settings'],{}).get('demo_focus_connected',True),'mode':'demo' if tenant['sample'] else 'unconfigured'},'mailbox':{'connected':bool(tenant['sample']),'mode':'demo' if tenant['sample'] else 'unconfigured'},'shivai':{'configured':bool(os.getenv('SHIVAI_WORKFLOW_URL') and os.getenv('SHIVAI_WORKFLOW_TOKEN'))}}}

@app.get('/api/rfqs/{rfq_id}')
def rfq_detail(rfq_id: str,user=Depends(current_user)):
    with transaction() as db:
        expire_holds(db,user['tenant_id'])
        rfq = get_rfq(db,user,rfq_id)
        rfq['lines'] = rfq_lines(db,rfq_id)
        discussion=discussion_rows(db,user['tenant_id'],rfq_id)
        for line in rfq['lines']:
            line['discussion']=[message for message in discussion if message['line_id']==line['id']]
            if line['product_id']:
                p = row(db,'SELECT * FROM products WHERE id=?',(line['product_id'],))
                line['availability'] = hidden_holders(available(db,p,rfq_id),user)
            line['candidates'] = [{k:v for k,v in p.items() if k not in ('bom',)} for p in candidate_products(db,user['tenant_id'],line['description'])]
            for candidate in line['candidates']:
                hidden_holders(candidate['availability'],user)
        rfq['quote'] = latest_quote(db,rfq_id)
        rfq['attachments'] = rows(db,'SELECT id,name,mime,pages FROM attachments WHERE rfq_id=?',(rfq_id,))
        for attachment in rfq['attachments']:
            attachment['pages'] = decode(attachment['pages'],[])
        rfq['comments'] = rows(db,'SELECT c.*,u.name author FROM comments c JOIN users u ON u.id=c.user_id WHERE c.rfq_id=? ORDER BY c.at',(rfq_id,))
        rfq['history'] = rows(db,'SELECT * FROM audit WHERE tenant_id=? AND entity=? ORDER BY seq DESC LIMIT 100',(user['tenant_id'],rfq_id))
        rfq['jobs'] = rows(db,'SELECT * FROM jobs WHERE rfq_id=? ORDER BY created_at DESC LIMIT 10',(rfq_id,))
        return rfq

@app.post('/api/rfqs')
def create_rfq(data: RfqInput,tasks: BackgroundTasks,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        if not row(db,'SELECT id FROM customers WHERE id=? AND tenant_id=?',(data.customer_id,user['tenant_id'])):
            raise HTTPException(422,'Choose a customer from this workspace.')
        owner = data.owner_id or user['id']
        if user['role']=='sales_executive': owner=user['id']
        if not row(db,'SELECT id FROM users WHERE id=? AND tenant_id=? AND active=1',(owner,user['tenant_id'])):
            raise HTTPException(422,'Choose an active workspace owner.')
        count = db.execute('SELECT COUNT(*) FROM rfqs WHERE tenant_id=?',(user['tenant_id'],)).fetchone()[0]
        rid=uid()
        number=f'RFQ-{datetime.now().strftime("%y%m")}-{1041+count}'
        insert(db,'rfqs',{'id':rid,'tenant_id':user['tenant_id'],'number':number,'customer_id':data.customer_id,'subject':data.subject,'body':data.body,'status':'new','owner_id':owner,'received_at':now(),'delivery_date':data.delivery_date,'source':'manual'})
        audit(db,user['tenant_id'],user['name'],'rfq.created',rid,{'number':number})
        job_id=queue_job(db,user['tenant_id'],rid) if data.automate and data.body.strip() else None
    if job_id: tasks.add_task(process_job,job_id)
    return {'id':rid,'number':number,'job_id':job_id}

@app.post('/api/rfqs/{rfq_id}/prepare')
def prepare(rfq_id: str,tasks: BackgroundTasks,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        rfq=get_rfq(db,user,rfq_id)
        if rfq['status'] in ('sent','won','lost'):
            raise HTTPException(409,'Create a quotation revision before preparing a sent RFQ again.')
        job_id=queue_job(db,user['tenant_id'],rfq_id)
        db.execute("UPDATE demo_operations SET status='preparing',job_id=? WHERE rfq_id=? AND status IN ('running','queued')",(job_id,rfq_id))
    tasks.add_task(process_job,job_id)
    return {'id':job_id}

@app.put('/api/rfqs/{rfq_id}/lines/{line_id}')
def edit_line(rfq_id: str,line_id: str,data: LineInput,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        get_rfq(db,user,rfq_id)
        line=row(db,'SELECT * FROM lines WHERE id=? AND rfq_id=?',(line_id,rfq_id))
        if not line: raise HTTPException(404,'Line not found.')
        if data.product_id and not row(db,'SELECT id FROM products WHERE id=? AND tenant_id=?',(data.product_id,user['tenant_id'])):
            raise HTTPException(422,'Product is not in this catalogue.')
        if data.review not in ('pending','approved'): raise HTTPException(422,'Invalid review state.')
        if data.omitted and not data.omit_reason.strip(): raise HTTPException(422,'A reason is required to omit a line.')
        if (data.price_override is not None and data.price_override != line['price_override']) and user['role'] not in MANAGERS:
            raise HTTPException(403,'Only managers can override catalogue prices.')
        values=data.model_dump()
        values['specs']=dump(data.specs)
        values['omitted']=int(data.omitted)
        db.execute('UPDATE lines SET '+','.join(k+'=?' for k in values)+' WHERE id=?',(*values.values(),line_id))
        invalidate_quote(db,rfq_id)
        audit(db,user['tenant_id'],user['name'],'line.updated',rfq_id,{'line_id':line_id,'before':line,'after':values})
    return {'ok':True}

@app.post('/api/rfqs/{rfq_id}/lines')
def add_line(rfq_id: str,data: LineInput,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        get_rfq(db,user,rfq_id)
        if data.product_id and not row(db,'SELECT id FROM products WHERE id=? AND tenant_id=?',(data.product_id,user['tenant_id'])):
            raise HTTPException(422,'Choose a product in this workspace.')
        if data.price_override is not None and user['role'] not in MANAGERS:
            raise HTTPException(403,'Only managers can set price overrides.')
        count=db.execute('SELECT COUNT(*) FROM lines WHERE rfq_id=?',(rfq_id,)).fetchone()[0]
        values=data.model_dump()
        if values['review'] not in ('pending','approved'): raise HTTPException(422,'Invalid review state.')
        if values['omitted'] and not values['omit_reason']: raise HTTPException(422,'Give an omission reason.')
        values.update(id=uid(),rfq_id=rfq_id,position=count+1,specs=dump(data.specs),source=dump({'type':'manual','excerpt':data.description}),omitted=int(data.omitted))
        insert(db,'lines',values)
        invalidate_quote(db,rfq_id)
        audit(db,user['tenant_id'],user['name'],'line.added',rfq_id,{'description':data.description})
    return {'ok':True}

@app.post('/api/rfqs/{rfq_id}/review-all')
def review_all(rfq_id: str,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        get_rfq(db,user,rfq_id)
        lines=rfq_lines(db,rfq_id)
        if any(not l['product_id'] or l['quantity']<=0 for l in lines if not l['omitted']):
            raise HTTPException(409,'Resolve missing products and quantities first.')
        db.execute("UPDATE lines SET review='approved' WHERE rfq_id=? AND omitted=0",(rfq_id,))
        invalidate_quote(db,rfq_id)
        audit(db,user['tenant_id'],user['name'],'lines.reviewed',rfq_id,{'count':len(lines)})
    return {'ok':True}

@app.post('/api/rfqs/{rfq_id}/draft')
def create_draft(rfq_id: str,data: DraftInput,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        quote=draft_quote(db,user,rfq_id,data.validity_days,data.delivery,data.installation)
    return quote

@app.post('/api/rfqs/{rfq_id}/submit')
def submit(rfq_id: str,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        get_rfq(db,user,rfq_id)
        submit_quote(db,user,rfq_id)
    return {'ok':True}

@app.post('/api/rfqs/{rfq_id}/approval')
def approve(rfq_id: str,data: ApprovalInput,user=Depends(current_user)):
    require(user,MANAGERS)
    with transaction() as db:
        approve_quote(db,user,rfq_id,data.quote_id,data.decision,data.comment)
    return {'ok':True}

@app.get('/api/rfqs/{rfq_id}/pdf')
def quote_pdf(rfq_id: str,user=Depends(current_user)):
    with transaction() as db:
        rfq=get_rfq(db,user,rfq_id)
        quote=latest_quote(db,rfq_id)
        if not quote: raise HTTPException(404,'Create a draft quotation first.')
        tenant=row(db,'SELECT * FROM tenants WHERE id=?',(user['tenant_id'],))
        pdf=render_quote(rfq,quote,decode(tenant['settings'],{}),bool(tenant['sample']))
        db.execute('INSERT OR REPLACE INTO pdf_reviews VALUES(?,?,?,?)',(quote['id'],user['id'],quote['digest'],now()))
        audit(db,user['tenant_id'],user['name'],'quotation.pdf_opened',rfq_id,{'version':quote['version']})
    return Response(pdf,media_type='application/pdf',headers={'Content-Disposition':f'inline; filename="{quote["number"]}-v{quote["version"]}.pdf"'})

@app.post('/api/rfqs/{rfq_id}/send')
def send(rfq_id: str,data: ApprovalInput,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        return send_sample(db,user,rfq_id,data.quote_id)

@app.post('/api/rfqs/{rfq_id}/outcome')
def outcome(rfq_id: str,data: dict,user=Depends(current_user)):
    require(user,EDITORS)
    result=data.get('outcome')
    if result not in ('won','lost','cancelled'): raise HTTPException(422,'Choose won, lost, or cancelled.')
    if not str(data.get('reason','')).strip(): raise HTTPException(422,'Record the reason for this outcome.')
    with transaction() as db:
        get_rfq(db,user,rfq_id)
        quote=latest_quote(db,rfq_id)
        if not quote or quote['status'] not in ('sent','won','lost','cancelled'): raise HTTPException(409,'Outcomes apply after sending a quotation.')
        db.execute('UPDATE quotes SET status=?,outcome=? WHERE id=?',(result,result,quote['id']))
        db.execute('UPDATE rfqs SET status=? WHERE id=?',(result,rfq_id))
        db.execute('UPDATE holds SET status=?,reason=? WHERE quote_id=?',('confirmed' if result=='won' else 'released',str(data['reason'])[:1000],quote['id']))
        audit(db,user['tenant_id'],user['name'],f'quotation.{result}',rfq_id,{'reason':str(data['reason'])[:1000]})
    return {'ok':True}

@app.post('/api/rfqs/{rfq_id}/comments')
def comment(rfq_id: str,data: CommentInput,user=Depends(current_user)):
    with transaction() as db:
        get_rfq(db,user,rfq_id)
        insert(db,'comments',{'id':uid(),'rfq_id':rfq_id,'user_id':user['id'],'body':data.body,'at':now()})
        audit(db,user['tenant_id'],user['name'],'comment.added',rfq_id,{'body':data.body})
    return {'ok':True}

@app.post('/api/rfqs/{rfq_id}/attachments')
async def upload(rfq_id: str,tasks: BackgroundTasks,file: UploadFile=File(...),user=Depends(current_user)):
    require(user,EDITORS)
    data=await file.read(12*1024*1024+1)
    if len(data)>12*1024*1024: raise HTTPException(413,'Maximum attachment size is 12 MB.')
    allowed={'.pdf','.docx','.xlsx','.csv','.txt','.eml','.jpg','.jpeg','.png','.webp','.heic'}
    name=Path(file.filename or 'attachment').name
    suffix=Path(name).suffix.lower()
    if suffix not in allowed: raise HTTPException(422,'This file type is not supported.')
    with transaction() as db:
        get_rfq(db,user,rfq_id)
    aid=uid()
    directory=store.DATA/'uploads'
    directory.mkdir(exist_ok=True)
    path=directory/(aid+suffix)
    path.write_bytes(data)
    try:
        pages=extract_pages(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise HTTPException(422,'The document could not be read. Try a standard PDF, DOCX, XLSX or text file.')
    with transaction() as db:
        digest=hashlib.sha256(data).hexdigest()
        existing=row(db,'SELECT id FROM attachments WHERE rfq_id=? AND sha256=?',(rfq_id,digest))
        if existing:
            path.unlink(missing_ok=True)
            return {'id':existing['id'],'duplicate':True}
        insert(db,'attachments',{'id':aid,'tenant_id':user['tenant_id'],'rfq_id':rfq_id,'name':name,'mime':file.content_type or 'application/octet-stream','path':str(path),'sha256':digest,'pages':dump(pages)})
        audit(db,user['tenant_id'],user['name'],'document.uploaded',rfq_id,{'name':name,'sha256':digest})
    return {'id':aid,'pages':len(pages),'requires_vision':any(p.get('requires_vision') for p in pages),'needs_ocr':suffix=='.pdf' and not any(p.get('text','').strip() for p in pages)}

@app.get('/api/attachments/{attachment_id}')
def download(attachment_id: str,user=Depends(current_user)):
    with transaction() as db:
        attachment=row(db,'SELECT * FROM attachments WHERE id=? AND tenant_id=?',(attachment_id,user['tenant_id']))
        if not attachment: raise HTTPException(404,'Attachment not found.')
        get_rfq(db,user,attachment['rfq_id'])
    return FileResponse(attachment['path'],filename=attachment['name'],media_type=attachment['mime'])

@app.get('/api/activity')
def activity(user=Depends(current_user)):
    with transaction() as db:
        scope=''
        params=[user['tenant_id']]
        if user['role']=='sales_executive':
            scope=' AND (entity IN (SELECT id FROM rfqs WHERE owner_id=?) OR actor=?)'
            params += [user['id'],user['name']]
        return rows(db,'SELECT * FROM audit WHERE tenant_id=?'+scope+' ORDER BY seq DESC LIMIT 150',params)

@app.get('/api/holds')
def holds(user=Depends(current_user)):
    with transaction() as db:
        expire_holds(db,user['tenant_id'])
        result=rows(db,'''SELECT h.*,p.name product,p.sku,p.kind,p.price,r.number rfq_number,r.id rfq_id,c.name customer,u.name owner FROM holds h JOIN products p ON p.id=h.product_id JOIN quotes q ON q.id=h.quote_id JOIN rfqs r ON r.id=q.rfq_id JOIN customers c ON c.id=r.customer_id JOIN users u ON u.id=r.owner_id WHERE h.tenant_id=? ORDER BY h.created_at DESC''',(user['tenant_id'],))
        if user['role']=='sales_executive':
            result=[{**h,'customer':'Another customer' if h['owner']!=user['name'] else h['customer']} for h in result]
        return result

@app.post('/api/holds/{hold_id}/release')
def release_hold(hold_id: str,data: CommentInput,user=Depends(current_user)):
    require(user,MANAGERS)
    with transaction() as db:
        hold=row(db,'SELECT * FROM holds WHERE id=? AND tenant_id=?',(hold_id,user['tenant_id']))
        if not hold: raise HTTPException(404,'Hold not found.')
        if hold['status'] not in ('active','confirmed'): raise HTTPException(409,'This hold is no longer active.')
        db.execute("UPDATE holds SET status='released',reason=? WHERE id=?",(data.body,hold_id))
        audit(db,user['tenant_id'],user['name'],'hold.released',hold['quote_id'],{'hold_id':hold_id,'reason':data.body})
    return {'ok':True}

@app.post('/api/customers')
def add_customer(data: dict,user=Depends(current_user)):
    require(user,EDITORS)
    if not str(data.get('name','')).strip() or not re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$',str(data.get('email',''))):
        raise HTTPException(422,'Customer name and valid email are required.')
    with transaction() as db:
        cid=uid()
        insert(db,'customers',{'id':cid,'tenant_id':user['tenant_id'],'name':str(data['name'])[:150],'email':str(data['email'])[:254],'contact':str(data.get('contact',''))[:150],'address':str(data.get('address',''))[:300]})
        audit(db,user['tenant_id'],user['name'],'customer.created',cid)
    return {'id':cid}

class ProductInput(BaseModel):
    sku: str = Field(min_length=2,max_length=64)
    name: str = Field(min_length=2,max_length=200)
    price: int = Field(ge=0,le=100000000)
    stock: float = Field(ge=0,le=10000000,allow_inf_nan=False)
    category: str = Field(default='Chairs',max_length=100)
    description: str = Field(default='',max_length=5000)
    material: str = Field(default='',max_length=100)
    color: str = Field(default='',max_length=100)
    finish: str = Field(default='',max_length=100)
    kind: str = 'chair'

@app.post('/api/catalogue/products')
def create_product(data: ProductInput,user=Depends(current_user)):
    require(user,MANAGERS)
    if not re.match(r'^[A-Za-z0-9._-]+$',data.sku): raise HTTPException(422,'SKU can contain letters, digits, dots, dashes and underscores.')
    if data.kind not in ('chair','meeting','lounge','desk','table','sofa','cabinet','roundtable'): raise HTTPException(422,'Choose a valid product illustration.')
    with transaction() as db:
        if row(db,'SELECT id FROM products WHERE tenant_id=? AND sku=?',(user['tenant_id'],data.sku)): raise HTTPException(409,'This SKU already exists. Use catalogue import to update it.')
        pid=uid()
        insert(db,'products',{**data.model_dump(),'id':pid,'tenant_id':user['tenant_id'],'synced_at':now()})
        audit(db,user['tenant_id'],user['name'],'catalogue.product_added',pid,{'sku':data.sku})
    return {'id':pid}

@app.post('/api/catalogue/import')
async def import_catalogue(file: UploadFile=File(...),user=Depends(current_user)):
    from decimal import Decimal, InvalidOperation
    import csv
    require(user,MANAGERS)
    content=await file.read(5*1024*1024+1)
    if len(content)>5*1024*1024: raise HTTPException(413,'CSV files must be 5 MB or smaller.')
    try:
        parsed=list(csv.DictReader(io.StringIO(content.decode('utf-8-sig'))))
        if not parsed or len(parsed)>5000: raise ValueError('Use a CSV with between 1 and 5,000 products.')
        products=[]
        for n,entry in enumerate(parsed,2):
            entry={k.strip().lower():str(v or '').strip() for k,v in entry.items() if k}
            if not {'sku','name','price','stock'}.issubset(entry): raise ValueError('Required columns: sku, name, price, stock.')
            price=Decimal(entry['price']);stock=Decimal(entry['stock'])
            if not price.is_finite() or not stock.is_finite(): raise ValueError(f'Non-finite price or stock on row {n}.')
            data=ProductInput(sku=entry['sku'],name=entry['name'],price=int((price*100).quantize(Decimal('1'))),stock=float(stock),category=entry.get('category','Chairs'),description=entry.get('description',''),material=entry.get('material',''),color=entry.get('color',''),finish=entry.get('finish',''),kind=entry.get('kind','chair'))
            if not re.match(r'^[A-Za-z0-9._-]+$',data.sku): raise ValueError(f'Invalid SKU on row {n}.')
            products.append(data)
    except (ValueError,UnicodeError,InvalidOperation) as error:
        raise HTTPException(422,str(error)[:300])
    if len({p.sku for p in products})!=len(products): raise HTTPException(422,'The CSV contains duplicate SKUs.')
    with transaction() as db:
        for product in products:
            existing=row(db,'SELECT id FROM products WHERE tenant_id=? AND sku=?',(user['tenant_id'],product.sku))
            values={**product.model_dump(),'synced_at':now()}
            if existing:
                db.execute('UPDATE products SET '+','.join(k+'=?' for k in values)+' WHERE id=?',(*values.values(),existing['id']))
            else:
                insert(db,'products',{**values,'id':uid(),'tenant_id':user['tenant_id']})
        audit(db,user['tenant_id'],user['name'],'catalogue.imported',None,{'products':len(products),'source':'CSV'})
    return {'imported':len(products)}

@app.post('/api/catalogue/refresh-sample')
def refresh_sample(user=Depends(current_user)):
    require(user,MANAGERS)
    with transaction() as db:
        tenant=row(db,'SELECT * FROM tenants WHERE id=?',(user['tenant_id'],))
        if not tenant['sample']: raise HTTPException(409,'Import verified stock or configure the Focus adapter to refresh live data.')
        db.execute('UPDATE products SET synced_at=? WHERE tenant_id=?',(now(),user['tenant_id']))
        audit(db,user['tenant_id'],user['name'],'catalogue.sample_refreshed',None,{'note':'Sample stock timestamp refreshed; no Focus API was called.'})
    return {'ok':True}

@app.post('/api/settings')
def save_settings(data: dict,user=Depends(current_user)):
    require(user,('administrator',))
    permitted={'company','address','payment_terms','warranty','signature','automation','approval_threshold','validity_days','baseline_minutes'}
    with transaction() as db:
        settings=tenant_settings(db,user['tenant_id'])
        updates={k:v for k,v in data.items() if k in permitted}
        for key in ('approval_threshold','validity_days','baseline_minutes'):
            if key in updates:
                try: updates[key]=max(0,min(1000,int(updates[key])))
                except (ValueError,TypeError): raise HTTPException(422,'Settings must have valid numeric values.')
        for key in ('company','address','payment_terms','warranty','signature'):
            if key in updates and (not isinstance(updates[key],str) or len(updates[key])>2000): raise HTTPException(422,'Invalid company settings.')
        if 'automation' in updates and type(updates['automation']) is not bool: raise HTTPException(422,'Automation must be on or off.')
        if 'automation' in updates and updates['automation']!=settings.get('automation',True):
            import time
            if not updates['automation']:settings['demo_pause_started']=time.time()
            elif settings.get('demo_pause_started'):
                settings['demo_clock_offset']=settings.get('demo_clock_offset',0)-(time.time()-settings.pop('demo_pause_started'))
        settings.update(updates)
        db.execute('UPDATE tenants SET settings=?,name=? WHERE id=?',(dump(settings),settings['company'],user['tenant_id']))
        audit(db,user['tenant_id'],user['name'],'settings.updated',None,{'fields':list(updates)})
    return settings

@app.post('/api/team')
def add_user(data: dict,user=Depends(current_user)):
    require(user,('administrator',))
    name,email,password,role=data.get('name',''),data.get('email',''),data.get('password',''),data.get('role','sales_executive')
    if role not in ROLES or len(name)<2 or len(password)<10 or not re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$',email):
        raise HTTPException(422,'Use a valid name, email, role and password of at least 10 characters.')
    with transaction() as db:
        if row(db,'SELECT id FROM users WHERE email=?',(email.lower(),)): raise HTTPException(409,'This email already has an account.')
        user_id=uid()
        insert(db,'users',{'id':user_id,'tenant_id':user['tenant_id'],'name':name[:150],'email':email.lower()[:254],'password':hash_password(password),'role':role})
        audit(db,user['tenant_id'],user['name'],'team.user_added',user_id,{'role':role})
    return {'id':user_id}

@app.get('/api/analytics')
def analytics(user=Depends(current_user)):
    require(user,('administrator','management'))
    with transaction() as db:
        rfqs=rfq_list(db,user)
        product_stats={}
        for rfq in rfqs:
            quote=latest_quote(db,rfq['id'])
            if not quote: continue
            for line in quote['lines']:
                if line.get('omitted'): continue
                key=line['product_id']
                stat=product_stats.setdefault(key,{'name':line['product_name'],'sku':line['sku'],'kind':line['kind'],'quoted':0,'won':0,'value':0})
                stat['quoted']+=line['quantity']
                stat['won']+=line['quantity'] if rfq['status']=='won' else 0
                stat['value']+=line['total']
        dates=sorted(r['received_at'][:10] for r in rfqs)
        days=[]
        for n in range(13,-1,-1):
            day=(datetime.now(timezone.utc)-timedelta(days=n)).date().isoformat()
            days.append({'date':day,'received':sum(r['received_at'].startswith(day) for r in rfqs),'won':sum(r['received_at'].startswith(day) and r['status']=='won' for r in rfqs)})
        return {'products':sorted(product_stats.values(),key=lambda s:s['value'],reverse=True),'daily':days,'coverage':{'from':dates[0] if dates else None,'to':now()[:10],'rfqs':len(rfqs)},'won':sum(r['status']=='won' for r in rfqs),'lost':sum(r['status']=='lost' for r in rfqs),'baseline_minutes':tenant_settings(db,user['tenant_id']).get('baseline_minutes'),'note':'Outcomes are recorded manually. Sample workspace metrics use invented source records; no historical Focus backfill is assumed.'}

@app.post('/api/stock-chat')
def stock_chat(data: CommentInput,user=Depends(current_user)):
    with transaction() as db:
        expire_holds(db,user['tenant_id'])
        question=data.body.strip()
        products=rows(db,'SELECT * FROM products WHERE tenant_id=?',(user['tenant_id'],))
        tokens=set(re.findall(r'[\w-]+',question.lower()))
        ranked=sorted(products,key=lambda p:sum(t in (p['name']+' '+p['sku']+' '+p['color']).lower() for t in tokens if len(t)>2),reverse=True)
        scores=[sum(t in (p['name']+' '+p['sku']+' '+p['color']).lower() for t in tokens if len(t)>2) for p in ranked]
        if not ranked or not scores[0]:
            return {'clarification':True,'answer':'Which product would you like to check? Choose a catalogue item or include its SKU, such as CHR-101-BK.','suggestions':[{'id':p['id'],'name':p['name'],'sku':p['sku']} for p in products[:4]]}
        if len(scores)>1 and scores[0]==scores[1]:
            return {'clarification':True,'answer':'A few products match. Please choose the exact model and finish.','suggestions':[{'id':p['id'],'name':p['name'],'sku':p['sku']} for p,s in zip(ranked,scores) if s==scores[0]]}
        product=ranked[0]
        stock=hidden_holders(available(db,product),user)
        answer=f"{stock['available']:g} available now"
        if stock['buildable']: answer+=f", plus {stock['buildable']:g} buildable in {stock['lead_days']} days."
        else: answer+='.'
        if stock['stale']: answer='Stock data is stale. Refresh the source before promising delivery. '+answer
        insert(db,'chat',{'id':uid(),'tenant_id':user['tenant_id'],'user_id':user['id'],'question':question,'answer':answer,'tool':'get_availability','at':now()})
        return {'answer':answer,'product':{k:product[k] for k in ('id','name','sku','kind','color')},'availability':stock,'tool':'get_availability','mode':'rules','note':'Exact quantities come from the availability service. This local assistant resolves product names using rules; no model call was made.'}

@app.post('/api/integrations/shivai/check')
async def check_shivai(user=Depends(current_user)):
    require(user,('administrator',))
    base=os.getenv('SHIVAI_WORKFLOW_URL','').rstrip('/')
    token=os.getenv('SHIVAI_WORKFLOW_TOKEN','')
    agent=os.getenv('SHIVAI_AGENT_ID','')
    tenant=os.getenv('SHIVAI_PLATFORM_TENANT_ID','')
    if not all((base,token,agent,tenant)):
        raise HTTPException(409,'Configure SHIVAI_WORKFLOW_URL, SHIVAI_WORKFLOW_TOKEN, SHIVAI_AGENT_ID and SHIVAI_PLATFORM_TENANT_ID on the server first.')
    if not base.startswith('https://') and not base.startswith(('http://127.0.0.1:','http://localhost:')):
        raise HTTPException(422,'Use HTTPS for the workflow service.')
    try:
        async with httpx.AsyncClient(timeout=15,follow_redirects=False) as client:
            response=await client.post(base+'/tools',headers={'Authorization':f'Bearer {token}'},json={'callContext':{'tenantId':tenant,'agentId':agent,'callId':'sales-connection-check','channel':'webrtc','language':'en'}})
            if response.status_code!=200: raise HTTPException(502,f'Workflow service refused the connection ({response.status_code}).')
            tools=response.json().get('tools',[])
    except httpx.HTTPError:
        raise HTTPException(502,'The workflow service could not be reached. Check its URL, token and tenant configuration.')
    return {'connected':True,'tools':[{'name':t.get('tool'),'description':t.get('description')} for t in tools]}

@app.get('/api/export/rfqs.csv')
def export_csv(user=Depends(current_user)):
    import csv
    out=io.StringIO()
    writer=csv.writer(out)
    writer.writerow(['Reference','Customer','Subject','Status','Owner','Received','Total AED'])
    with transaction() as db:
        for r in rfq_list(db,user):
            totals=decode(r['quote_totals'],{})
            values=[r['number'],r['customer'],r['subject'],r['status'],r['owner'],r['received_at'],totals.get('total',0)/100]
            writer.writerow([("'"+v) if isinstance(v,str) and v.startswith(('=','+','-','@')) else v for v in values])
    return Response(out.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="shivai-rfqs.csv"'})

# The built React application and API share an origin, so auth cookies stay HttpOnly.
DIST=Path(__file__).resolve().parent.parent/'dist'
if DIST.exists():
    app.mount('/assets',StaticFiles(directory=DIST/'assets'),name='assets')

@app.get('/favicon.svg')
def favicon():
    return Response('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 40 40"><rect width="40" height="40" rx="12" fill="#2756e8"/><path d="M25 10H17a6 6 0 0 0 0 12h6a4 4 0 0 1 0 8H13M19 6v28" fill="none" stroke="white" stroke-width="3" stroke-linecap="round"/></svg>',media_type='image/svg+xml')

@app.get('/{path:path}')
def frontend(path: str):
    if path.startswith('api/'):
        raise HTTPException(404,'API route not found.')
    if (DIST/'index.html').exists(): return FileResponse(DIST/'index.html',headers={'Cache-Control':'no-store'})
    return {'service':'ShivAi Sales Automation API','health':'/api/health','frontend':'Deploy the frontend separately and proxy /api requests to this service.'}

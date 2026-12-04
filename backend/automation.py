import os
import time
from .db import audit, decode, dump, now, row, rows, transaction, uid
from .domain import candidate_products, draft_quote
from .documents import extract_requirements

STAGES = [('intake','Read and classify enquiry'),('extraction','Extract source-linked requirements'),('matching','Match catalogue products'),('pricing','Calculate pricing and availability'),('review','Prepare human review')]

def process_job(job_id):
    try:
        with transaction() as db:
            job = row(db,'SELECT * FROM jobs WHERE id=?',(job_id,))
            if not job or job['status'] not in ('queued','running'):
                return
            tenant = row(db,'SELECT * FROM tenants WHERE id=?',(job['tenant_id'],))
            settings = decode(tenant['settings'],{})
            if not settings.get('automation',True):
                db.execute("UPDATE jobs SET status='paused',updated_at=? WHERE id=?",(now(),job_id))
                return
            db.execute("UPDATE jobs SET status='running',attempts=attempts+1 WHERE id=?",(job_id,))
        for key,label in STAGES:
            with transaction() as db:
                job = row(db,'SELECT * FROM jobs WHERE id=?',(job_id,))
                settings = decode(row(db,'SELECT settings FROM tenants WHERE id=?',(job['tenant_id'],))['settings'],{})
                if not settings.get('automation',True):
                    db.execute("UPDATE jobs SET status='paused',updated_at=? WHERE id=?",(now(),job_id))
                    return
                employee_stage={'intake':'intake','extraction':'intake','matching':'matching','pricing':'quotation','review':'quotation'}[key]
                profiles=rows(db,'SELECT * FROM demo_employees WHERE tenant_id=? AND stage=?',(job['tenant_id'],employee_stage))
                if profiles and not any(p['active'] for p in profiles):
                    db.execute("UPDATE jobs SET status='paused',error=?,updated_at=? WHERE id=?",('Assigned digital employee is paused. Resume the employee and prepare the RFQ again.',now(),job_id))
                    return
                db.execute('UPDATE jobs SET stage=?,updated_at=? WHERE id=?',(key,now(),job_id))
                rfq = row(db,'SELECT * FROM rfqs WHERE id=?',(job['rfq_id'],))
                if key == 'extraction' and not row(db,'SELECT id FROM lines WHERE rfq_id=?',(rfq['id'],)):
                    extracted = extract_requirements(rfq['body'])
                    attachments = rows(db,'SELECT * FROM attachments WHERE rfq_id=?',(rfq['id'],))
                    for attachment in attachments:
                        for page in decode(attachment['pages'],[]):
                            extracted += extract_requirements(page.get('text',''),{'type':'attachment','attachment_id':attachment['id'],'file':attachment['name'],**{k:v for k,v in page.items() if k != 'text'}})
                    seen=set()
                    extracted=[l for l in extracted if not ((l['description'].strip().lower(),l['quantity']) in seen or seen.add((l['description'].strip().lower(),l['quantity'])))]
                    for n,line in enumerate(extracted,1):
                        db.execute('INSERT INTO lines(id,rfq_id,position,description,quantity,source,specs) VALUES(?,?,?,?,?,?,?)',(uid(),rfq['id'],n,line['description'],line['quantity'],dump(line['source']),dump(line['specs'])))
                if key == 'matching':
                    for line in rows(db,'SELECT * FROM lines WHERE rfq_id=?',(rfq['id'],)):
                        if line['review'] == 'approved' or line['product_id']:
                            continue
                        choices = candidate_products(db,job['tenant_id'],line['description'])
                        if choices and choices[0]['score'] >= 50:
                            best = choices[0]
                            db.execute('UPDATE lines SET product_id=?,score=?,differences=?,review=\'pending\' WHERE id=?',(best['id'],best['score'],dump(best['differences']),line['id']))
                if key == 'pricing':
                    actor = {'id':rfq['owner_id'],'name':'Quote Agent','tenant_id':job['tenant_id'],'role':'administrator'}
                    lines = rows(db,'SELECT * FROM lines WHERE rfq_id=?',(rfq['id'],))
                    if lines and all(l['product_id'] and l['quantity']>0 for l in lines if not l['omitted']):
                        draft_quote(db,actor,rfq['id'])
                if key == 'review':
                    quote=row(db,'SELECT status FROM quotes WHERE rfq_id=? ORDER BY version DESC LIMIT 1',(rfq['id'],))
                    final_state='ready_to_send' if quote and quote['status']=='approved' else 'awaiting_approval' if quote and quote['status']=='awaiting_approval' else 'needs_review'
                    db.execute('UPDATE rfqs SET status=? WHERE id=?',(final_state,rfq['id']))
                    db.execute("UPDATE jobs SET status='completed',result=?,updated_at=? WHERE id=?",(dump({'mode':'rules','note':'Rules-based preparation. Product choices and extracted specifications require human review.'}),now(),job_id))
                stage={'intake':'intake','extraction':'intake','matching':'matching','pricing':'quotation','review':'quotation'}[key]
                employee=row(db,'SELECT * FROM demo_employees WHERE tenant_id=? AND stage=? AND active=1 LIMIT 1',(job['tenant_id'],stage))
                actor=employee['name']+' · Digital Employee' if employee else 'Orchestrator'
                audit(db,job['tenant_id'],actor,f'automation.{key}',rfq['id'],{'job_id':job_id,'step':label,'mode':'demo' if tenant['sample'] else 'rules','model_cost':0})
                if employee:
                    db.execute('INSERT INTO demo_employee_runs(id,tenant_id,employee_id,rfq_id,status,task,result,created_at) VALUES(?,?,?,?,?,?,?,?)',(uid(),job['tenant_id'],employee['id'],rfq['id'],'completed',label,dump({'mode':'demo','summary':label,'job_id':job_id}),now()))
                if key=='review':
                    db.execute("UPDATE demo_employee_runs SET status='completed' WHERE rfq_id=? AND status='queued'",(rfq['id'],))
            time.sleep(.12)
    except Exception as error:
        with transaction() as db:
            job = row(db,'SELECT * FROM jobs WHERE id=?',(job_id,))
            db.execute("UPDATE jobs SET status='failed',error=?,updated_at=? WHERE id=?",(str(error)[:500],now(),job_id))
            if job:
                audit(db,job['tenant_id'],'Orchestrator','automation.needs_human',job['rfq_id'],{'reason':str(error)[:500]})

def queue_job(db, tenant, rfq_id):
    existing = row(db,"SELECT id FROM jobs WHERE rfq_id=? AND status IN ('queued','running')",(rfq_id,))
    if existing:
        return existing['id']
    job_id = uid()
    db.execute('INSERT INTO jobs(id,tenant_id,rfq_id,status,stage,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',(job_id,tenant,rfq_id,'queued','intake',now(),now()))
    return job_id

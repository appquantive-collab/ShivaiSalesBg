"""A persistent demo clock and resource-aware preparation queue, never a claimed live model ETA."""
import heapq
import time
from datetime import datetime
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from .auth import current_user, EDITORS, MANAGERS, require
from .automation import queue_job, process_job
from .db import audit, decode, dump, now, row, rows, transaction, uid
from .seed import insert

STAGES=[{'key':'intake','name':'Reading the enquiry','employee':'Maya','detail':'Reading email, BOQ and source requirements','seconds':120},
        {'key':'matching','name':'Matching catalogue products','employee':'Arjun','detail':'Comparing specifications and catalogue alternatives','seconds':240},
        {'key':'quotation','name':'Preparing the quotation','employee':'Nora','detail':'Checking stock, prices, VAT and quotation terms','seconds':180}]
router=APIRouter(prefix='/api/demo/operations')

def start_batch(db,tenant):
    settings=decode(tenant['settings'],{})
    clock=time.time()+settings.get('demo_clock_offset',0)
    templates=rows(db,"SELECT * FROM rfqs WHERE tenant_id=? AND id IN ('rfq-1','rfq-5','rfq-11') ORDER BY id",(tenant['id'],))
    for index,template in enumerate(templates):
        # New presentation enquiries keep their own source and review history.
        count=db.execute('SELECT COUNT(*) FROM rfqs WHERE tenant_id=?',(tenant['id'],)).fetchone()[0]
        rid=uid();reference=f'RFQ-{datetime.now().strftime("%y%m")}-{1041+count}'
        subject=['Executive zone furniture · Design District','Reception fit-out · Marina offices','Headquarters workstations · Phase 3'][index]
        insert(db,'rfqs',{'id':rid,'tenant_id':tenant['id'],'number':reference,'customer_id':template['customer_id'],'subject':subject,'body':template['body'],'status':'processing','owner_id':template['owner_id'],'received_at':now(),'delivery_date':template['delivery_date'],'source':'demo_preparation'})
        for source in rows(db,'SELECT * FROM lines WHERE rfq_id=? ORDER BY position',(template['id'],)):
            source.update(id=uid(),rfq_id=rid,review='pending',product_id=None)
            insert(db,'lines',source)
        stage=[1,2,0][index];elapsed=[130,390,40][index]
        prior=sum(s['seconds'] for s in STAGES[:stage])
        elapsed_stage=elapsed-prior
        insert(db,'demo_operations',{'id':uid(),'tenant_id':tenant['id'],'rfq_id':rid,'status':'running','stage':stage,'durations':dump([s['seconds'] for s in STAGES]),'started_at':clock-elapsed,'stage_started_at':clock-elapsed_stage,'stage_due_at':clock-elapsed_stage+STAGES[stage]['seconds'],'created_at':now()})
        audit(db,tenant['id'],STAGES[stage]['employee']+' · Digital Employee','demo.preparation_started',rid,{'mode':'simulated','stage':STAGES[stage]['name'],'estimated_total_seconds':540})

def ensure_operations():
    with transaction() as db:
        for tenant in rows(db,'SELECT * FROM tenants WHERE sample=1'):
            if not row(db,'SELECT id FROM demo_operations WHERE tenant_id=? LIMIT 1',(tenant['id'],)):
                start_batch(db,tenant)

def snapshot(db,user):
    tenant=row(db,'SELECT * FROM tenants WHERE id=?',(user['tenant_id'],))
    if not tenant or not tenant['sample']:
        return {'rfqs':[],'employees':[],'mode':'none'},[]
    settings=decode(tenant['settings'],{});real_now=time.time();clock=(settings.get('demo_pause_started',real_now) if not settings.get('automation',True) else real_now)+settings.get('demo_clock_offset',0)
    jobs=[]
    work=rows(db,"SELECT * FROM demo_operations WHERE tenant_id=? AND status IN ('running','queued','preparing') ORDER BY started_at",(user['tenant_id'],))
    if settings.get('automation',True):
        for operation in work:
            if operation['status']=='preparing':
                job=row(db,'SELECT status FROM jobs WHERE id=?',(operation['job_id'],))
                if job and job['status']=='completed':
                    db.execute("UPDATE demo_operations SET status='completed' WHERE id=?",(operation['id'],))
                continue
            employee=row(db,'SELECT active FROM demo_employees WHERE tenant_id=? AND stage=? LIMIT 1',(user['tenant_id'],STAGES[operation['stage']]['key']))
            if employee and not employee['active']:
                continue
            if operation['status']=='running' and operation['stage_due_at']<=clock:
                stage=operation['stage']
                audit(db,user['tenant_id'],STAGES[stage]['employee']+' · Digital Employee','demo.preparation_step_completed',operation['rfq_id'],{'step':STAGES[stage]['name'],'mode':'simulated'})
                if stage==len(STAGES)-1:
                    job=queue_job(db,user['tenant_id'],operation['rfq_id']);jobs.append(job)
                    db.execute("UPDATE demo_operations SET status='preparing',job_id=? WHERE id=?",(job,operation['id']))
                else:
                    db.execute("UPDATE demo_operations SET status='queued',stage=stage+1,stage_started_at=NULL,stage_due_at=NULL WHERE id=?",(operation['id'],))
        for stage,definition in enumerate(STAGES):
            occupied=row(db,"SELECT id FROM demo_operations WHERE tenant_id=? AND stage=? AND status='running'",(user['tenant_id'],stage))
            employee=row(db,'SELECT active FROM demo_employees WHERE tenant_id=? AND stage=? LIMIT 1',(user['tenant_id'],definition['key']))
            if not occupied and (not employee or employee['active']):
                queued=row(db,"SELECT * FROM demo_operations WHERE tenant_id=? AND stage=? AND status='queued' ORDER BY started_at LIMIT 1",(user['tenant_id'],stage))
                if queued:
                    duration=decode(queued['durations'])[stage]
                    db.execute("UPDATE demo_operations SET status='running',stage_started_at=?,stage_due_at=? WHERE id=?",(clock,clock+duration,queued['id']))
                    audit(db,user['tenant_id'],definition['employee']+' · Digital Employee','demo.preparation_step_started',queued['rfq_id'],{'step':definition['name'],'estimate_seconds':duration,'mode':'simulated'})
    if settings.get('automation',True) and settings.get('demo_auto_batches',True) and not row(db,"SELECT id FROM demo_operations WHERE tenant_id=? AND status!='completed'",(user['tenant_id'],)):
        start_batch(db,tenant)
        audit(db,user['tenant_id'],'ShivAi Demo','demo.batch_auto_repeated',None,{'mode':'simulated'})
    work=rows(db,"SELECT o.*,r.number,r.subject,c.name customer FROM demo_operations o JOIN rfqs r ON r.id=o.rfq_id JOIN customers c ON c.id=r.customer_id WHERE o.tenant_id=? AND o.status IN ('running','queued','preparing') ORDER BY o.started_at",(user['tenant_id'],))
    # Forecast a three-stage resource-constrained queue. One employee handles one
    # task at a time; parallel stages do not incorrectly sum to wall-clock time.
    busy=[0.0]*len(STAGES);events=[];finish={};counter=0;lookup={o['id']:o for o in work}
    for operation in work:
        durations=decode(operation['durations']);stage=operation['stage']
        if operation['status']=='preparing':finish[operation['id']]=3;continue
        if operation['status']=='running':
            remaining=max(1,operation['stage_due_at']-clock);busy[stage]=max(busy[stage],remaining)
            if stage==len(STAGES)-1:finish[operation['id']]=remaining
            else:heapq.heappush(events,(remaining,counter,stage+1,operation['id']));counter+=1
        else:heapq.heappush(events,(0,counter,stage,operation['id']));counter+=1
    while events:
        ready,_,stage,oid=heapq.heappop(events);duration=decode(lookup[oid]['durations'])[stage]
        end=max(ready,busy[stage])+duration;busy[stage]=end
        if stage==len(STAGES)-1:finish[oid]=end
        else:heapq.heappush(events,(end,counter,stage+1,oid));counter+=1
    result=[]
    for operation in work:
        stage=operation['stage'];durations=decode(operation['durations']);remaining=max(0,(operation['stage_due_at'] or clock+durations[stage])-clock)
        effort=remaining+sum(durations[stage+1:]) if operation['status']!='preparing' else 3
        progress=min(99,round((sum(durations)-effort)/sum(durations)*100))
        result.append({'id':operation['id'],'rfq_id':operation['rfq_id'],'number':operation['number'],'subject':operation['subject'],'customer':operation['customer'],'status':operation['status'],'stage':stage,'stage_name':STAGES[stage]['name'] if operation['status']!='preparing' else 'Saving the review-ready draft','employee':STAGES[stage]['employee'],'detail':STAGES[stage]['detail'],'total_seconds':sum(durations),'elapsed_seconds':max(0,clock-operation['started_at']),'step_remaining_seconds':remaining,'remaining_seconds':finish.get(operation['id'],effort),'effort_seconds':effort,'progress':progress,'stages':STAGES})
    employees=[]
    # Keep the shared scheduler running for the tenant, but only expose work
    # belonging to the signed-in executive in their dashboard.
    if user['role']=='sales_executive':
        own={r['id'] for r in rows(db,'SELECT id FROM rfqs WHERE tenant_id=? AND owner_id=?',(user['tenant_id'],user['id']))}
        result=[r for r in result if r['rfq_id'] in own]
    for employee in rows(db,'SELECT * FROM demo_employees WHERE tenant_id=? ORDER BY kind,name',(user['tenant_id'],)):
        stage_index=next((i for i,s in enumerate(STAGES) if s['key']==employee['stage']),None)
        assigned=next((o for o in result if o['stage']==stage_index and o['status']=='running'),None) if stage_index is not None else None
        if employee['stage']=='stock':assigned=next((o for o in result if o['stage']==2 and o['status']=='running'),None)
        queue=[o for o in result if stage_index is not None and (o['stage']<stage_index or o['stage']==stage_index and o['status']=='queued')]
        task=assigned['detail'] if assigned else 'Ready for the next assignment'
        eta=assigned['step_remaining_seconds'] if assigned else 0
        status='working' if assigned else 'available'
        typical=STAGES[stage_index]['seconds'] if stage_index is not None else 60 if employee['stage'] in ('stock','followup') else 90
        if employee['stage']=='stock' and assigned:
            elapsed_step=max(0,clock-(lookup[assigned['id']]['stage_started_at'] or clock))
            eta=max(0,60-elapsed_step)
            task='Validating finished stock, BOM components and existing holds' if eta else 'Stock checks complete; supporting Nora’s quotation'
            if not eta:status='available'
        if employee['stage']=='followup':
            waiting=db.execute("SELECT COUNT(*) FROM demo_emails WHERE tenant_id=? AND classification='Follow-up' AND direction='received' AND is_read=0",(user['tenant_id'],)).fetchone()[0]
            if waiting:status='queued';task=f'{waiting} customer follow-ups ready to draft';eta=60
        if employee['kind']=='voice':task='Available for customer clarification calls';typical=90
        if not employee['active']:status='paused';task='Paused by your team';eta=0
        employees.append({'id':employee['id'],'name':employee['name'],'title':employee['title'],'kind':employee['kind'],'color':employee['color'],'status':status,'task':task,'rfq_id':assigned['rfq_id'] if assigned else None,'rfq_number':assigned['number'] if assigned else None,'remaining_seconds':eta,'typical_seconds':typical,'queued_count':len(queue)})
    completed=db.execute("SELECT COUNT(*) FROM demo_operations o JOIN rfqs r ON r.id=o.rfq_id WHERE o.tenant_id=? AND o.status='completed'"+(' AND r.owner_id=?' if user['role']=='sales_executive' else ''),(user['tenant_id'],user['id']) if user['role']=='sales_executive' else (user['tenant_id'],)).fetchone()[0]
    return {'rfqs':result,'employees':employees,'total_effort_seconds':sum(r['effort_seconds'] for r in result),'all_ready_seconds':max((r['remaining_seconds'] for r in result),default=0),'next_ready_seconds':min((r['remaining_seconds'] for r in result),default=0),'as_of':real_now,'mode':'demo','paused':not settings.get('automation',True),'auto_repeat':settings.get('demo_auto_batches',True),'completed':completed},jobs

@router.post('/auto-repeat')
def auto_repeat(data:dict,user=Depends(current_user)):
    require(user,MANAGERS)
    if not isinstance(data.get('enabled'),bool):raise HTTPException(422,'Choose whether to repeat batches.')
    with transaction() as db:
        tenant=row(db,'SELECT * FROM tenants WHERE id=? AND sample=1',(user['tenant_id'],))
        if not tenant:raise HTTPException(403,'Demo workspace required.')
        settings=decode(tenant['settings'],{});settings['demo_auto_batches']=data['enabled']
        db.execute('UPDATE tenants SET settings=? WHERE id=?',(dump(settings),user['tenant_id']))
        audit(db,user['tenant_id'],user['name'],'demo.batch_repeat_changed',None,{'enabled':data['enabled']})
    return {'ok':True}

@router.post('/advance')
def advance(data:dict,tasks:BackgroundTasks,user=Depends(current_user)):
    require(user,EDITORS)
    try:seconds=max(1,min(600,int(data.get('seconds',120))))
    except (TypeError,ValueError):raise HTTPException(422,'Enter a valid demo-clock interval.')
    with transaction() as db:
        tenant=row(db,'SELECT * FROM tenants WHERE id=? AND sample=1',(user['tenant_id'],))
        if not tenant:raise HTTPException(403,'Demo workspace required.')
        settings=decode(tenant['settings'],{});settings['demo_clock_offset']=settings.get('demo_clock_offset',0)+seconds
        if not settings.get('automation',True):raise HTTPException(409,'Resume automation before advancing the demo clock.')
        db.execute('UPDATE tenants SET settings=? WHERE id=?',(dump(settings),user['tenant_id']))
        state,jobs=snapshot(db,user)
    for job in jobs:tasks.add_task(process_job,job)
    return {'ok':True,'seconds':seconds,'operations':state}

@router.post('/new-batch')
def new_batch(user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        tenant=row(db,'SELECT * FROM tenants WHERE id=? AND sample=1',(user['tenant_id'],))
        if not tenant:raise HTTPException(403,'Demo workspace required.')
        if row(db,"SELECT id FROM demo_operations WHERE tenant_id=? AND status!='completed'",(user['tenant_id'],)):
            raise HTTPException(409,'Finish the current preparation batch before starting another.')
        start_batch(db,tenant)
    return {'ok':True}

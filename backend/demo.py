"""Explicitly simulated integrations and employees for the Libero presentation."""
import hashlib
from datetime import datetime, timedelta, timezone
from typing import List, Literal
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import BaseModel, Field

from .auth import current_user, require, EDITORS, MANAGERS
from .db import audit, decode, dump, now, row, rows, transaction, uid
from .domain import available, get_rfq, invalidate_quote, rfq_lines
from .seed import insert
from .automation import queue_job, process_job

router=APIRouter(prefix='/api/demo')

def refresh_mock_feed(db,tenant):
    if not tenant or not tenant['sample']:return
    settings=decode(tenant['settings'],{})
    if not settings.get('demo_focus_connected',True):return
    stamp=settings.get('demo_focus_synced_at')
    try:elapsed=(datetime.now(timezone.utc)-datetime.fromisoformat(stamp)).total_seconds() if stamp else 100000
    except (ValueError,TypeError):elapsed=100000
    if elapsed<900:return
    settings.update(demo_focus_synced_at=now(),demo_focus_version=settings.get('demo_focus_version',1)+1)
    db.execute('UPDATE tenants SET settings=? WHERE id=?',(dump(settings),tenant['id']))
    db.execute('UPDATE products SET synced_at=? WHERE tenant_id=?',(now(),tenant['id']))
    db.execute('UPDATE demo_mailboxes SET synced_at=? WHERE tenant_id=? AND connected=1',(now(),tenant['id']))
    audit(db,tenant['id'],'Focus Demo Adapter','demo.focus_auto_synced',None,{'mode':'scheduled mock feed refresh','stock_quantities_unchanged':True})

def ensure_demo():
    with transaction() as db:
        tenants=rows(db,'SELECT * FROM tenants WHERE sample=1')
        for tenant in tenants:
            tid=tenant['id']
            if row(db,'SELECT id FROM demo_mailboxes WHERE tenant_id=?',(tid,)):
                continue
            mailboxes=[('sales','Sales team','sales@libero.example','Microsoft 365'),('projects','Projects','projects@libero.example','Microsoft 365'),('quotes','Quotations','quotations@libero.example','Google Workspace'),('export','Export enquiries','exports@libero.example','Google Workspace')]
            for key,name,email,provider in mailboxes:
                insert(db,'demo_mailboxes',{'id':tid+'-'+key,'tenant_id':tid,'name':name,'email':email,'provider':provider,'synced_at':now()})
            for n,rfq in enumerate(rows(db,'SELECT r.*,c.contact,c.email FROM rfqs r JOIN customers c ON c.id=r.customer_id WHERE r.tenant_id=? ORDER BY r.received_at DESC',(tid,))):
                insert(db,'demo_emails',{'id':uid(),'tenant_id':tid,'mailbox_id':tid+'-'+mailboxes[n%4][0],'rfq_id':rfq['id'],'sender':rfq['contact'],'sender_email':rfq['email'],'subject':rfq['subject'],'body':rfq['body'],'received_at':rfq['received_at'],'classification':'RFQ','is_read':int(n>3)})
            extras=[
                ('sales','Amelia Watson','procurement@dubaidesign.example','RFQ: New workspace seating · Business Bay','Dear Libero team,\n\nWe are fitting out a new workspace in Business Bay. Could you share a quotation for:\n\n14 x Vista Meeting Chair — grey fabric\n4 x Forma Executive Desk — oak\n\nPlease confirm stock and delivery availability. Our requested delivery date is 20 December.\n\nRegards,\nAmelia','RFQ',None),
                ('projects','Sophie Laurent','projects@palmhospitality.example','Re: Palm Jumeirah · guest lounge — finish clarification','Hello,\n\nThank you for the recommendations. Could your team give me a quick call to confirm the lounge chair finish and delivery access? We would prefer a cream boucle finish.\n\nBest,\nSophie','Follow-up','rfq-3'),
                ('quotes','Khalid Mansoor','purchasing@emiratesbusiness.example','Any update on our executive furniture quotation?','Hi team,\n\nCould you please let me know where the quotation stands? We are hoping to finalise the selection this week.\n\nThanks,\nKhalid','Follow-up','rfq-2'),
                ('export','Nora Jensen','studio@nordinteriors.example','Purchase order received · Studio workstation samples','Hello Libero team,\n\nPlease find our order confirmation for the approved workstation samples. Kindly acknowledge receipt.\n\nRegards,\nNora','PO',None),
            ]
            for n,(box,sender,email,subject,body,classification,rid) in enumerate(extras):
                insert(db,'demo_emails',{'id':uid(),'tenant_id':tid,'mailbox_id':tid+'-'+box,'rfq_id':rid,'sender':sender,'sender_email':email,'subject':subject,'body':body,'received_at':(datetime.now(timezone.utc)-timedelta(minutes=4+n*13)).isoformat(),'classification':classification})
            employees=[
                ('maya','Maya','RFQ Intake Specialist','digital','intake','violet','Reads connected inboxes, classifies enquiries and extracts source-linked requirements.',['mail.read','document.extract','rfq.create']),
                ('arjun','Arjun','Product & Matching Specialist','digital','matching','blue','Compares requirements with the Focus catalogue, explains differences and suggests alternatives.',['catalogue.search','image.compare','specification.check']),
                ('nora','Nora','Quotation Specialist','digital','quotation','green','Prepares quotations using deterministic pricing, availability and VAT services.',['pricing.calculate','get_availability','quotation.draft']),
                ('ishaan','Ishaan','Stock & BOM Analyst','digital','stock','amber','Checks finished goods, component stock, existing holds and buildable quantities.',['get_availability','bom.read','holds.read']),
                ('zara-ai','Zara','Customer Follow-up Specialist','digital','followup','violet','Drafts contextual status replies and clarification requests for human approval.',['rfq.status','email.draft','approval.request']),
                ('ava','Ava','Voice Clarification Specialist','voice','clarification','blue','Handles a guided clarification call when the customer needs a conversation.',['call.simulate','transcript.read','clarification.propose']),
            ]
            for key,name,title,kind,stage,color,description,tools in employees:
                insert(db,'demo_employees',{'id':tid+'-'+key,'tenant_id':tid,'name':name,'title':title,'kind':kind,'stage':stage,'color':color,'description':description,'tools':dump(tools)})
            # A customer reference is an explicitly illustrated demo asset, not an actual customer photo.
            for line in rows(db,"SELECT id,source FROM lines WHERE rfq_id='rfq-3' ORDER BY position LIMIT 1"):
                source=decode(line['source'],{})
                source['reference_image']={'kind':'lounge','color':'Cream','label':'Customer reference · demo illustration'}
                db.execute('UPDATE lines SET source=? WHERE id=?',(dump(source),line['id']))
            settings=decode(tenant['settings'],{})
            settings.update(demo_focus_synced_at=now(),demo_focus_version=1)
            settings['demo_focus_connected']=True
            db.execute('UPDATE tenants SET settings=? WHERE id=?',(dump(settings),tid))
            audit(db,tid,'ShivAi Demo','demo.workspace_ready',None,{'mailboxes':4,'digital_employees':5,'voice_employees':1,'focus':'simulated read-only connection'})

def require_demo(db,user):
    tenant=row(db,'SELECT * FROM tenants WHERE id=?',(user['tenant_id'],))
    if not tenant or not tenant['sample']:
        raise HTTPException(403,'This action is available in the demo workspace only.')
    return tenant

def demo_state(db,user):
    boxes=rows(db,'SELECT m.*,(SELECT COUNT(*) FROM demo_emails e WHERE e.mailbox_id=m.id AND is_read=0 AND direction=\'received\') unread FROM demo_mailboxes m WHERE m.tenant_id=? ORDER BY m.name',(user['tenant_id'],))
    employees=rows(db,'SELECT e.*,(SELECT COUNT(*) FROM demo_employee_runs r WHERE r.employee_id=e.id) run_count FROM demo_employees e WHERE e.tenant_id=? ORDER BY e.kind,e.name',(user['tenant_id'],))
    for employee in employees:employee['tools']=decode(employee['tools'],[])
    runs=rows(db,'SELECT r.*,e.name employee,e.title,e.kind,e.color,q.number rfq_number FROM demo_employee_runs r JOIN demo_employees e ON e.id=r.employee_id LEFT JOIN rfqs q ON q.id=r.rfq_id WHERE r.tenant_id=? ORDER BY r.created_at DESC LIMIT 40',(user['tenant_id'],))
    if user['role']=='sales_executive':
        own={r['id'] for r in rows(db,'SELECT id FROM rfqs WHERE tenant_id=? AND owner_id=?',(user['tenant_id'],user['id']))}
        runs=[r for r in runs if r['rfq_id'] in own]
    for run in runs:run['result']=decode(run['result'],{})
    return {'mailboxes':boxes,'employees':employees,'employee_runs':runs}

@router.get('/emails')
def list_emails(user=Depends(current_user)):
    with transaction() as db:
        tenant=require_demo(db,user)
        from .followups import prepare_replies, deliver_due_replies
        prepare_replies(db,tenant);deliver_due_replies(db,tenant)
        emails=rows(db,'SELECT e.*,m.name mailbox,m.email mailbox_email,m.provider,r.number rfq_number,s.scheduled_for,s.status schedule_status,a.source_id source_email_id FROM demo_emails e JOIN demo_mailboxes m ON m.id=e.mailbox_id LEFT JOIN rfqs r ON r.id=e.rfq_id LEFT JOIN demo_reply_schedules s ON s.email_id=e.id LEFT JOIN demo_auto_replies a ON a.draft_id=e.id WHERE e.tenant_id=? ORDER BY e.received_at DESC',(user['tenant_id'],))
        if user['role']=='sales_executive':
            own={r['id'] for r in rows(db,'SELECT id FROM rfqs WHERE owner_id=?',(user['id'],))}
            emails=[e for e in emails if not e['rfq_id'] or e['rfq_id'] in own]
        return emails

@router.post('/emails/{email_id}/read')
def mark_read(email_id:str,user=Depends(current_user)):
    with transaction() as db:
        require_demo(db,user)
        db.execute('UPDATE demo_emails SET is_read=1 WHERE id=? AND tenant_id=?',(email_id,user['tenant_id']))
    return {'ok':True}

@router.post('/mailboxes/{mailbox_id}/toggle')
def toggle_mailbox(mailbox_id:str,user=Depends(current_user)):
    require(user,MANAGERS)
    with transaction() as db:
        require_demo(db,user)
        box=row(db,'SELECT * FROM demo_mailboxes WHERE id=? AND tenant_id=?',(mailbox_id,user['tenant_id']))
        if not box:raise HTTPException(404,'Demo mailbox not found.')
        db.execute('UPDATE demo_mailboxes SET connected=? WHERE id=?',(not box['connected'],mailbox_id))
        audit(db,user['tenant_id'],user['name'],'demo.mailbox_toggled',mailbox_id,{'connected':not box['connected']})
    return {'ok':True}

@router.post('/sync')
def sync_demo(user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        tenant=require_demo(db,user)
        if not decode(tenant['settings'],{}).get('demo_focus_connected',True):
            raise HTTPException(409,'Resume the demo Focus connection before synchronising.')
        db.execute('UPDATE demo_mailboxes SET synced_at=? WHERE tenant_id=? AND connected=1',(now(),user['tenant_id']))
        db.execute('UPDATE products SET synced_at=? WHERE tenant_id=?',(now(),user['tenant_id']))
        settings=decode(tenant['settings'],{})
        settings['demo_focus_synced_at']=now()
        settings['demo_focus_version']=settings.get('demo_focus_version',1)+1
        db.execute('UPDATE tenants SET settings=? WHERE id=?',(dump(settings),user['tenant_id']))
        audit(db,user['tenant_id'],'Focus Demo Adapter','demo.focus_synced',None,{'products':db.execute('SELECT COUNT(*) FROM products WHERE tenant_id=?',(user['tenant_id'],)).fetchone()[0],'mode':'mock'})
    return {'message':'Demo mailboxes and Focus catalogue refreshed. No external service was contacted.'}

@router.post('/focus/toggle')
def toggle_focus(user=Depends(current_user)):
    require(user,MANAGERS)
    with transaction() as db:
        tenant=require_demo(db,user);settings=decode(tenant['settings'],{})
        settings['demo_focus_connected']=not settings.get('demo_focus_connected',True)
        db.execute('UPDATE tenants SET settings=? WHERE id=?',(dump(settings),user['tenant_id']))
        audit(db,user['tenant_id'],user['name'],'demo.focus_connection_changed',None,{'connected':settings['demo_focus_connected']})
    return {'ok':True}

@router.post('/focus/stock-arrival')
def stock_arrival(data:dict,user=Depends(current_user)):
    require(user,MANAGERS)
    try:quantity=float(data.get('quantity',0))
    except (TypeError,ValueError):raise HTTPException(422,'Enter a valid quantity.')
    if not 0<quantity<=10000:raise HTTPException(422,'Quantity must be between 1 and 10,000.')
    with transaction() as db:
        tenant=require_demo(db,user)
        if not decode(tenant['settings'],{}).get('demo_focus_connected',True):raise HTTPException(409,'Resume the demo connection first.')
        product=row(db,'SELECT * FROM products WHERE id=? AND tenant_id=?',(data.get('product_id'),user['tenant_id']))
        if not product:raise HTTPException(404,'Choose a product from this workspace.')
        db.execute('UPDATE products SET stock=stock+?,synced_at=? WHERE id=?',(quantity,now(),product['id']))
        audit(db,user['tenant_id'],'Focus Demo Adapter','demo.stock_arrival',product['id'],{'sku':product['sku'],'quantity':quantity,'warehouse':'Dubai Main','mode':'mock source event'})
    return {'ok':True,'message':'Mock Focus stock arrival imported. Availability and holds use the updated quantity.'}

@router.post('/scenarios/new-enquiry')
def new_demo_enquiry(user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        require_demo(db,user)
        box=row(db,'SELECT * FROM demo_mailboxes WHERE tenant_id=? AND connected=1 ORDER BY name LIMIT 1',(user['tenant_id'],))
        if not box:raise HTTPException(409,'Resume at least one demo mailbox.')
        eid=uid()
        insert(db,'demo_emails',{'id':eid,'tenant_id':user['tenant_id'],'mailbox_id':box['id'],'sender':'Amelia Watson','sender_email':'procurement@dubaidesign.example','subject':'New office fit-out enquiry · Business Bay','body':'Dear Libero team,\n\nPlease quote these items for our new Business Bay office:\n\n6 x Vista Meeting Chair — grey fabric\n3 x Forma Executive Desk — oak\n2 x Linea Storage Cabinet — white\n\nPlease include lead time, stock availability and delivery.\n\nRegards,\nAmelia Watson','received_at':now(),'classification':'RFQ'})
        audit(db,user['tenant_id'],'Connected Demo Mailbox','demo.enquiry_arrived',None,{'email_id':eid,'mailbox':box['email']})
    return {'id':eid}

@router.post('/emails/{email_id}/process')
def process_email(email_id:str,tasks:BackgroundTasks,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        require_demo(db,user)
        email=row(db,'SELECT * FROM demo_emails WHERE id=? AND tenant_id=?',(email_id,user['tenant_id']))
        if not email:raise HTTPException(404,'Email not found.')
        if email['rfq_id']:
            return {'rfq_id':email['rfq_id'],'existing':True}
        if email['classification']!='RFQ':raise HTTPException(409,'This message is not an RFQ. Purchase-order processing is outside Phase 1.')
        box=row(db,'SELECT * FROM demo_mailboxes WHERE id=?',(email['mailbox_id'],))
        if not box['connected']:raise HTTPException(409,'Resume this demo mailbox before processing.')
        customer=row(db,'SELECT * FROM customers WHERE tenant_id=? AND email=?',(user['tenant_id'],email['sender_email']))
        if not customer:raise HTTPException(409,'Add this customer before converting the enquiry.')
        count=db.execute('SELECT COUNT(*) FROM rfqs WHERE tenant_id=?',(user['tenant_id'],)).fetchone()[0]
        rid=uid();reference=f'RFQ-{datetime.now().strftime("%y%m")}-{1041+count}'
        insert(db,'rfqs',{'id':rid,'tenant_id':user['tenant_id'],'number':reference,'customer_id':customer['id'],'subject':email['subject'],'body':email['body'],'status':'new','owner_id':user['id'],'received_at':email['received_at'],'source':'demo_mailbox'})
        db.execute('UPDATE demo_emails SET rfq_id=?,is_read=1,status=\'processed\' WHERE id=?',(rid,email_id))
        audit(db,user['tenant_id'],'Maya · Digital Employee','rfq.received',rid,{'mailbox':box['email'],'sender':email['sender'],'demo':True})
        job=queue_job(db,user['tenant_id'],rid)
    tasks.add_task(process_job,job)
    return {'rfq_id':rid,'job_id':job}

class RunInput(BaseModel):
    rfq_id:str
    task:str=''

@router.post('/employees/{employee_id}/toggle')
def toggle_employee(employee_id:str,user=Depends(current_user)):
    require(user,MANAGERS)
    with transaction() as db:
        require_demo(db,user)
        employee=row(db,'SELECT * FROM demo_employees WHERE id=? AND tenant_id=?',(employee_id,user['tenant_id']))
        if not employee:raise HTTPException(404,'Employee not found.')
        db.execute('UPDATE demo_employees SET active=? WHERE id=?',(not employee['active'],employee_id))
        audit(db,user['tenant_id'],user['name'],'employee.availability_changed',employee_id,{'active':not employee['active']})
    return {'ok':True}

STAGE_LABELS={'intake':'RFQ intake','matching':'Product matching','quotation':'Quotation preparation','stock':'Stock & BOM checks','followup':'Customer follow-up','clarification':'Voice clarification','general':'General assistant'}

class EmployeeInput(BaseModel):
    name:str=Field(min_length=2,max_length=40)
    title:str=Field(min_length=2,max_length=80)
    description:str=Field(min_length=10,max_length=400)
    kind:Literal['digital','voice']='digital'
    stage:Literal['intake','matching','quotation','stock','followup','clarification','general']='general'
    color:Literal['blue','violet','green','amber']='blue'
    tools:List[str]=Field(default_factory=list,max_length=12)

def clean_employee(db,user,data,employee_id=None):
    name=' '.join(data.name.split())
    if '·' in name:raise HTTPException(422,'Employee names cannot contain “·”.')
    clash=row(db,'SELECT id FROM demo_employees WHERE tenant_id=? AND lower(name)=lower(?) AND id<>?',(user['tenant_id'],name,employee_id or ''))
    if clash:raise HTTPException(409,'Another employee already uses this name. Choose a different name.')
    tools=[]
    for tool in data.tools:
        tool=tool.strip()
        if not tool:continue
        if len(tool)>40:raise HTTPException(422,'Each tool name must be 40 characters or fewer.')
        if tool not in tools:tools.append(tool)
    stage='clarification' if data.kind=='voice' else data.stage
    if data.kind=='digital' and stage=='clarification':raise HTTPException(422,'Voice clarification needs a voice employee.')
    return {'name':name,'title':' '.join(data.title.split()),'description':data.description.strip(),'kind':data.kind,'stage':stage,'color':data.color,'tools':tools}

@router.post('/employees')
def create_employee(data:EmployeeInput,user=Depends(current_user)):
    require(user,MANAGERS)
    with transaction() as db:
        require_demo(db,user)
        values=clean_employee(db,user,data)
        eid=user['tenant_id']+'-custom-'+uid()[:10]
        insert(db,'demo_employees',{'id':eid,'tenant_id':user['tenant_id'],**values,'tools':dump(values['tools']),'custom':1,'created_at':now()})
        audit(db,user['tenant_id'],user['name'],'employee.created',eid,{'name':values['name'],'kind':values['kind'],'stage':values['stage']})
    return {'id':eid}

@router.put('/employees/{employee_id}')
def update_employee(employee_id:str,data:EmployeeInput,user=Depends(current_user)):
    require(user,MANAGERS)
    with transaction() as db:
        require_demo(db,user)
        employee=row(db,'SELECT * FROM demo_employees WHERE id=? AND tenant_id=?',(employee_id,user['tenant_id']))
        if not employee:raise HTTPException(404,'Employee not found.')
        values=clean_employee(db,user,data,employee_id)
        if not employee['custom']:
            # Built-in employees are wired into the preparation pipeline, item discussions
            # and audit history by name and responsibility, so those stay fixed.
            if values['name']!=employee['name']:raise HTTPException(409,'Built-in employees keep their name so their history stays connected.')
            if values['kind']!=employee['kind'] or values['stage']!=employee['stage']:raise HTTPException(409,'Built-in employees keep their type and responsibility.')
        changed={k:v for k,v in values.items() if (decode(employee['tools'],[]) if k=='tools' else employee[k])!=v}
        if changed:
            db.execute('UPDATE demo_employees SET name=?,title=?,description=?,kind=?,stage=?,color=?,tools=? WHERE id=?',(values['name'],values['title'],values['description'],values['kind'],values['stage'],values['color'],dump(values['tools']),employee_id))
            audit(db,user['tenant_id'],user['name'],'employee.updated',employee_id,{'fields':sorted(changed)})
    return {'ok':True}

@router.delete('/employees/{employee_id}')
def delete_employee(employee_id:str,user=Depends(current_user)):
    require(user,MANAGERS)
    with transaction() as db:
        require_demo(db,user)
        employee=row(db,'SELECT * FROM demo_employees WHERE id=? AND tenant_id=?',(employee_id,user['tenant_id']))
        if not employee:raise HTTPException(404,'Employee not found.')
        if not employee['custom']:raise HTTPException(409,'Built-in employees can be paused but not removed.')
        db.execute('DELETE FROM demo_employee_runs WHERE employee_id=? AND tenant_id=?',(employee_id,user['tenant_id']))
        db.execute('DELETE FROM demo_employees WHERE id=?',(employee_id,))
        audit(db,user['tenant_id'],user['name'],'employee.removed',employee_id,{'name':employee['name']})
    return {'ok':True}

@router.get('/employees/{employee_id}/report')
def employee_report(employee_id:str,days:int=14,user=Depends(current_user)):
    days=max(7,min(days,90))
    with transaction() as db:
        require_demo(db,user)
        employee=row(db,'SELECT e.*,(SELECT COUNT(*) FROM demo_employee_runs r WHERE r.employee_id=e.id) run_count FROM demo_employees e WHERE e.id=? AND e.tenant_id=?',(employee_id,user['tenant_id']))
        if not employee:raise HTTPException(404,'Employee not found.')
        employee['tools']=decode(employee['tools'],[])
        employee['stage_label']=STAGE_LABELS.get(employee['stage'],employee['stage'])
        runs=rows(db,'SELECT r.id,r.rfq_id,r.status,r.task,r.created_at,q.number rfq_number,c.name customer FROM demo_employee_runs r LEFT JOIN rfqs q ON q.id=r.rfq_id LEFT JOIN customers c ON c.id=q.customer_id WHERE r.employee_id=? AND r.tenant_id=? ORDER BY r.created_at DESC',(employee_id,user['tenant_id']))
        # Automated work is recorded in the append-only audit log under "<name> · <kind> Employee".
        actions=rows(db,"SELECT a.action,a.entity,a.at,a.detail,q.number rfq_number FROM audit a LEFT JOIN rfqs q ON q.id=a.entity WHERE a.tenant_id=? AND a.actor LIKE ? ORDER BY a.seq DESC",(user['tenant_id'],employee['name']+' · %'))
        replies=rows(db,'SELECT d.rfq_id,d.kind,d.status,d.created_at,d.updated_at,q.number rfq_number FROM line_discussions d LEFT JOIN rfqs q ON q.id=d.rfq_id WHERE d.tenant_id=? AND d.employee_name=? ORDER BY d.created_at DESC',(user['tenant_id'],employee['name']))
        if user['role']=='sales_executive':
            own={r['id'] for r in rows(db,'SELECT id FROM rfqs WHERE tenant_id=? AND owner_id=?',(user['tenant_id'],user['id']))}
            runs=[r for r in runs if r['rfq_id'] in own]
            actions=[a for a in actions if a['entity'] in own]
            replies=[d for d in replies if d['rfq_id'] in own]
    today=datetime.now(timezone.utc).date()
    window=[(today-timedelta(days=days-1-i)).isoformat() for i in range(days)]
    daily={d:{'date':d,'tasks':0,'actions':0} for d in window}
    for r in runs:
        if r['created_at'][:10] in daily:daily[r['created_at'][:10]]['tasks']+=1
    for a in actions:
        if a['at'][:10] in daily:daily[a['at'][:10]]['actions']+=1
    def grouped(items,key):
        counts={}
        for item in items:counts[item[key]]=counts.get(item[key],0)+1
        return [{'name':k,'count':v} for k,v in sorted(counts.items(),key=lambda kv:-kv[1])]
    rfqs={}
    for kind,items,stamp in (('tasks',runs,'created_at'),('actions',actions,'at'),('replies',replies,'created_at')):
        for item in items:
            rid=item.get('rfq_id') or item.get('entity')
            if not rid or not item.get('rfq_number'):continue
            entry=rfqs.setdefault(rid,{'rfq_id':rid,'number':item['rfq_number'],'tasks':0,'actions':0,'replies':0,'last_at':item[stamp]})
            entry[kind]+=1;entry['last_at']=max(entry['last_at'],item[stamp])
    timeline=[{'type':'task','at':r['created_at'],'label':r['task'],'status':r['status'],'rfq_id':r['rfq_id'],'rfq_number':r['rfq_number']} for r in runs]
    timeline+=[{'type':'action','at':a['at'],'label':a['action'],'status':'completed','rfq_id':a['entity'] if a['rfq_number'] else None,'rfq_number':a['rfq_number']} for a in actions]
    timeline.sort(key=lambda t:t['at'],reverse=True)
    stamps=[r['created_at'] for r in runs]+[a['at'] for a in actions]+[d['created_at'] for d in replies]
    completed=sum(1 for r in runs if r['status']=='completed')
    answered=sum(1 for d in replies if d['status'] not in ('queued',))
    return {'employee':employee,'days':days,'totals':{'tasks':len(runs),'completed':completed,'in_progress':sum(1 for r in runs if r['status'] in ('queued','running')),'failed':sum(1 for r in runs if r['status']=='failed'),'actions':len(actions),'replies':len(replies),'replies_answered':answered,'rfqs':len(rfqs),'tasks_in_window':sum(d['tasks'] for d in daily.values()),'actions_in_window':sum(d['actions'] for d in daily.values())},
        'completion_rate':round(completed/len(runs)*100) if runs else None,
        'first_active':min(stamps) if stamps else None,'last_active':max(stamps) if stamps else None,
        'daily':list(daily.values()),'tasks_by_type':grouped(runs,'task')[:8],'actions_by_type':grouped(actions,'action')[:8],
        'replies_by_kind':grouped(replies,'kind'),'rfqs':sorted(rfqs.values(),key=lambda r:r['last_at'],reverse=True)[:12],'timeline':timeline[:60]}

@router.post('/employees/{employee_id}/run')
def run_employee(employee_id:str,data:RunInput,tasks:BackgroundTasks,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        require_demo(db,user)
        employee=row(db,'SELECT * FROM demo_employees WHERE id=? AND tenant_id=?',(employee_id,user['tenant_id']))
        if not employee:raise HTTPException(404,'Employee not found.')
        if not employee['active']:raise HTTPException(409,'Resume this employee before assigning work.')
        rfq=get_rfq(db,user,data.rfq_id)
        result={};job=None
        if employee['kind']=='voice':
            transcript=[{'speaker':employee['name'],'text':f"Hello {rfq['contact'].split(' ')[0]}, this is {employee['name']} from Libero’s sales team. Is now a good time to confirm the details of your furniture enquiry?"},{'speaker':rfq['contact'],'text':'Yes, thank you for calling. We would like to confirm the colour, finish and delivery access.'},{'speaker':employee['name'],'text':'For the lounge seating, I have cream boucle upholstery and a natural frame finish. Is that correct?'},{'speaker':rfq['contact'],'text':'That is correct. Please use the cream boucle option. There is a service lift, and our site team can receive delivery on weekdays.'},{'speaker':employee['name'],'text':'Thank you. I will pass those details to the quotation team. They will confirm availability and delivery timing in the reviewed quotation.'},{'speaker':rfq['contact'],'text':'Perfect, please share the quotation by email once it is ready.'}]
            result={'mode':'simulated_voice','transcript':transcript,'summary':'Customer confirmed cream boucle, natural finish and service-lift access. Delivery date still requires confirmation.','proposal':{'color':'Cream','material':'Boucle / oak','finish':'Natural'},'duration_seconds':86,'requires_human_review':True}
        elif employee['stage']=='followup':
            box=row(db,'SELECT * FROM demo_mailboxes WHERE tenant_id=? ORDER BY name LIMIT 1',(user['tenant_id'],))
            state={'needs_review':'being reviewed by our sales team','awaiting_approval':'awaiting internal approval','ready_to_send':'approved and ready for final PDF review','sent':'already shared with you','new':'being prepared'}.get(rfq['status'],'being followed up by our team')
            body=f"Hello {rfq['contact'].split(' ')[0]},\n\nThank you for your enquiry. Your quotation {rfq['number']} is currently {state}. We are checking your requested specifications, availability and delivery details.\n\nWe will share the reviewed quotation once the checks are complete. Please let us know if there is anything else we should account for.\n\nKind regards,\nLibero Sales Team"
            eid=uid()
            insert(db,'demo_emails',{'id':eid,'tenant_id':user['tenant_id'],'mailbox_id':box['id'],'rfq_id':rfq['id'],'sender':'Zara · Digital Employee','sender_email':box['email'],'subject':'Re: '+rfq['subject'],'body':body,'received_at':now(),'classification':'Follow-up','is_read':1,'direction':'draft','status':'draft'})
            result={'mode':'demo','draft_id':eid,'body':body,'recipient':rfq['customer_email'],'requires_human_approval':True}
        elif employee['stage']=='stock':
            details=[]
            for line in rfq_lines(db,rfq['id']):
                if not line['product_id']:continue
                product=row(db,'SELECT * FROM products WHERE id=?',(line['product_id'],))
                stock=available(db,product,rfq['id'])
                details.append({'product':product['name'],'sku':product['sku'],'requested':line['quantity'],'available':stock['available'],'buildable':stock['buildable'],'atp':stock['atp'],'limiting':stock['limiting']})
            result={'mode':'demo','availability':details,'summary':'Availability checked against the shared deterministic engine. No stock was changed.'}
        elif employee['stage']=='general':
            lines=rfq_lines(db,rfq['id'])
            matched=sum(1 for l in lines if l['product_id'])
            pending=sum(1 for l in lines if l.get('review')!='approved')
            briefing={'Status':rfq['status'].replace('_',' '),'Items':len(lines),'Matched':matched,'Awaiting review':pending,'Delivery':rfq.get('delivery_date') or 'Not specified'}
            result={'mode':'demo','briefing':briefing,'summary':f"{rfq['number']} for {rfq['customer']}: {len(lines)} items, {matched} matched to the catalogue, {pending} still awaiting review. Nothing was changed."}
        else:
            if rfq['status'] in ('sent','won','lost','cancelled'):raise HTTPException(409,'Choose an open RFQ for preparation.')
            job=queue_job(db,user['tenant_id'],rfq['id'])
            result={'mode':'demo','job_id':job,'summary':'Preparation queued: intake, product matching, pricing and a human-review handoff.'}
        run_id=uid()
        insert(db,'demo_employee_runs',{'id':run_id,'tenant_id':user['tenant_id'],'employee_id':employee_id,'rfq_id':rfq['id'],'status':'completed' if not job else 'queued','task':data.task or employee['title'],'result':dump(result),'created_at':now()})
        audit(db,user['tenant_id'],employee['name']+' · '+('Voice Employee' if employee['kind']=='voice' else 'Digital Employee'),'employee.task_completed' if not job else 'employee.task_queued',rfq['id'],{'run_id':run_id,'stage':employee['stage'],'mode':'demo'})
    if job:tasks.add_task(process_job,job)
    return {'id':run_id,'result':result}

@router.post('/runs/{run_id}/apply-clarification')
def apply_clarification(run_id:str,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        require_demo(db,user)
        run=row(db,'SELECT * FROM demo_employee_runs WHERE id=? AND tenant_id=?',(run_id,user['tenant_id']))
        if not run:raise HTTPException(404,'Run not found.')
        rfq=get_rfq(db,user,run['rfq_id']);result=decode(run['result'],{})
        if result.get('mode')!='simulated_voice':raise HTTPException(409,'This run has no voice clarification.')
        if result.get('applied'):return {'ok':True,'already_applied':True}
        lines=rfq_lines(db,rfq['id'])
        target=next((l for l in lines if 'lounge' in l['description'].lower()),None)
        if not target:raise HTTPException(409,'This scenario clarifies lounge seating. Choose the Palm Jumeirah enquiry for the guided demo.')
        specs={**target['specs'],**result['proposal']}
        source={**target['source'],'clarification_run':run_id,'clarification_source':'Reviewed simulated voice transcript'}
        db.execute('UPDATE lines SET specs=?,source=?,review=\'pending\' WHERE id=?',(dump(specs),dump(source),target['id']))
        invalidate_quote(db,rfq['id'])
        result['applied']=True
        db.execute('UPDATE demo_employee_runs SET result=? WHERE id=?',(dump(result),run_id))
        audit(db,user['tenant_id'],user['name'],'voice.clarification_applied',rfq['id'],{'run_id':run_id,'line_id':target['id'],'requires_fresh_review':True})
    return {'ok':True}

class ReplyInput(BaseModel):
    body:str=Field(min_length=1,max_length=10000)

@router.put('/drafts/{email_id}')
def edit_reply(email_id:str,data:ReplyInput,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        require_demo(db,user)
        email=row(db,"SELECT * FROM demo_emails WHERE id=? AND tenant_id=? AND direction='draft'",(email_id,user['tenant_id']))
        if not email:raise HTTPException(404,'Draft not found.')
        get_rfq(db,user,email['rfq_id'])
        db.execute("UPDATE demo_reply_schedules SET status='cancelled' WHERE email_id=? AND status='scheduled'",(email_id,))
        db.execute("UPDATE demo_emails SET body=?,status='draft',approval_digest=NULL,approved_by=NULL WHERE id=?",(data.body,email_id))
    return {'ok':True}

@router.post('/drafts/{email_id}/approve')
def approve_reply(email_id:str,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        require_demo(db,user)
        email=row(db,"SELECT * FROM demo_emails WHERE id=? AND tenant_id=? AND direction='draft'",(email_id,user['tenant_id']))
        if not email:raise HTTPException(404,'Draft not found.')
        get_rfq(db,user,email['rfq_id'])
        if email['status']=='scheduled':raise HTTPException(409,'Cancel the current schedule before approving again.')
        digest=hashlib.sha256(email['body'].encode()).hexdigest()
        db.execute("UPDATE demo_emails SET status='approved',approval_digest=?,approved_by=? WHERE id=?",(digest,user['id'],email_id))
        audit(db,user['tenant_id'],user['name'],'email.reply_approved',email['rfq_id'],{'email_id':email_id,'digest':digest})
    return {'ok':True}

@router.post('/drafts/{email_id}/send')
def send_reply(email_id:str,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        require_demo(db,user)
        email=row(db,'SELECT * FROM demo_emails WHERE id=? AND tenant_id=?',(email_id,user['tenant_id']))
        if not email:raise HTTPException(404,'Draft not found.')
        get_rfq(db,user,email['rfq_id'])
        if email['status']=='sent':return {'ok':True,'already_sent':True}
        if email['status']!='approved' or email['approval_digest']!=hashlib.sha256(email['body'].encode()).hexdigest():raise HTTPException(409,'Approve the current reply text before simulating delivery.')
        db.execute("UPDATE demo_emails SET status='sent',direction='sent' WHERE id=?",(email_id,))
        audit(db,user['tenant_id'],user['name'],'email.reply_simulated',email['rfq_id'],{'email_id':email_id})
    return {'ok':True,'message':'Reply delivery simulated. No external email was sent.'}

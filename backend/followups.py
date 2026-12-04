"""Prepared sample replies and a persistent, approval-bound simulated outbox."""
import hashlib
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from .auth import current_user, require, EDITORS
from .db import audit, decode, now, row, rows, transaction, uid
from .domain import get_rfq
from .seed import insert

router=APIRouter(prefix='/api/demo/drafts')

def prepare_replies(db,tenant):
    settings=decode(tenant['settings'],{})
    if not tenant['sample'] or not settings.get('automation',True):return
    employee=row(db,"SELECT * FROM demo_employees WHERE tenant_id=? AND stage='followup'",(tenant['id'],))
    if not employee or not employee['active']:return
    sources=rows(db,"SELECT e.* FROM demo_emails e JOIN demo_mailboxes m ON m.id=e.mailbox_id LEFT JOIN demo_auto_replies a ON a.source_id=e.id WHERE e.tenant_id=? AND e.direction='received' AND e.classification='Follow-up' AND e.rfq_id IS NOT NULL AND a.source_id IS NULL AND m.connected=1",(tenant['id'],))
    for source in sources:
        rfq=row(db,'SELECT r.*,c.contact,c.email FROM rfqs r JOIN customers c ON c.id=r.customer_id WHERE r.id=? AND r.tenant_id=?',(source['rfq_id'],tenant['id']))
        if not rfq:continue
        state={'needs_review':'being reviewed by our sales team','awaiting_approval':'awaiting internal approval','ready_to_send':'approved and awaiting final PDF review','sent':'already shared with you','processing':'being prepared by our quotation team'}.get(rfq['status'],'being followed up by our team')
        detail=('We have noted your requested cream upholstery and natural finish. Our team will review the exact product, stock and site-access requirements before confirming the final specification.' if 'finish' in source['subject'].lower() else f"Your quotation {rfq['number']} is currently {state}. We are checking the requested specifications, stock availability and delivery details before confirming the next step.")
        body=f"Hello {rfq['contact'].split(' ')[0]},\n\nThank you for following up. {detail}\n\nWe will keep you updated once the review is complete. Please let us know if your requirements or requested delivery date have changed.\n\nKind regards,\nLibero Sales Team"
        eid=uid();box=row(db,'SELECT * FROM demo_mailboxes WHERE id=?',(source['mailbox_id'],))
        insert(db,'demo_emails',{'id':eid,'tenant_id':tenant['id'],'mailbox_id':box['id'],'rfq_id':rfq['id'],'sender':'Zara · Digital Employee','sender_email':box['email'],'subject':'Re: '+source['subject'].removeprefix('Re: '),'body':body,'received_at':now(),'classification':'Follow-up','is_read':1,'direction':'draft','status':'draft'})
        db.execute('INSERT INTO demo_auto_replies VALUES(?,?,?)',(source['id'],eid,tenant['id']))
        audit(db,tenant['id'],'Zara · Digital Employee','email.reply_prepared',rfq['id'],{'email_id':eid,'source_id':source['id'],'mode':'scripted demo','requires_human_approval':True})

def deliver_due_replies(db,tenant,stamp=None):
    settings=decode(tenant['settings'],{})
    if not tenant['sample'] or not settings.get('automation',True):return
    employee=row(db,"SELECT active FROM demo_employees WHERE tenant_id=? AND stage='followup'",(tenant['id'],))
    if not employee or not employee['active']:return
    stamp=stamp or datetime.now(timezone.utc)
    due=rows(db,"SELECT s.*,e.body,e.approval_digest,e.approved_by,e.status email_status,e.direction,e.rfq_id,m.connected FROM demo_reply_schedules s JOIN demo_emails e ON e.id=s.email_id JOIN demo_mailboxes m ON m.id=e.mailbox_id WHERE s.tenant_id=? AND s.status='scheduled' AND s.scheduled_for<=?",(tenant['id'],stamp.isoformat()))
    for item in due:
        if not item['connected']:continue
        digest=hashlib.sha256(item['body'].encode()).hexdigest()
        authorized=all(row(db,'SELECT id FROM users WHERE id=? AND tenant_id=? AND active=1 AND role IN (?,?,?)',(person,tenant['id'],*EDITORS)) for person in (item['approved_by'],item['scheduled_by']))
        if item['email_status']!='scheduled' or item['direction']!='draft' or item['approved_digest']!=digest or item['approval_digest']!=digest or not authorized:
            db.execute("UPDATE demo_reply_schedules SET status='cancelled' WHERE email_id=?",(item['email_id'],))
            db.execute("UPDATE demo_emails SET status='draft',approval_digest=NULL,approved_by=NULL WHERE id=? AND direction='draft'",(item['email_id'],))
            audit(db,tenant['id'],'Zara · Digital Employee','email.schedule_invalidated',item['rfq_id'],{'email_id':item['email_id']})
            continue
        db.execute("UPDATE demo_emails SET status='sent',direction='sent' WHERE id=?",(item['email_id'],))
        db.execute("UPDATE demo_reply_schedules SET status='sent',sent_at=? WHERE email_id=?",(stamp.isoformat(),item['email_id']))
        audit(db,tenant['id'],'Zara · Digital Employee','email.scheduled_reply_simulated',item['rfq_id'],{'email_id':item['email_id'],'scheduled_for':item['scheduled_for'],'mode':'no external email sent'})

class ScheduleInput(BaseModel):
    scheduled_for:datetime

@router.post('/{email_id}/schedule')
def schedule_reply(email_id:str,data:ScheduleInput,user=Depends(current_user)):
    require(user,EDITORS)
    when=data.scheduled_for
    if when.tzinfo is None:raise HTTPException(422,'Include a timezone in the scheduled time.')
    when=when.astimezone(timezone.utc)
    if when<=datetime.now(timezone.utc) or when>datetime.now(timezone.utc)+timedelta(days=30):raise HTTPException(422,'Choose a future time within the next 30 days.')
    with transaction() as db:
        email=row(db,"SELECT e.* FROM demo_emails e JOIN tenants t ON t.id=e.tenant_id WHERE e.id=? AND e.tenant_id=? AND t.sample=1 AND e.direction='draft'",(email_id,user['tenant_id']))
        if not email:raise HTTPException(404,'Demo draft not found.')
        get_rfq(db,user,email['rfq_id'])
        digest=hashlib.sha256(email['body'].encode()).hexdigest()
        if email['status'] not in ('approved','scheduled') or email['approval_digest']!=digest:raise HTTPException(409,'Approve the current reply text before scheduling it.')
        db.execute("INSERT INTO demo_reply_schedules VALUES(?,?,?,'scheduled',?,?,NULL) ON CONFLICT(email_id) DO UPDATE SET scheduled_for=excluded.scheduled_for,status='scheduled',approved_digest=excluded.approved_digest,scheduled_by=excluded.scheduled_by,sent_at=NULL",(email_id,user['tenant_id'],when.isoformat(),digest,user['id']))
        db.execute("UPDATE demo_emails SET status='scheduled' WHERE id=?",(email_id,))
        audit(db,user['tenant_id'],user['name'],'email.reply_scheduled',email['rfq_id'],{'email_id':email_id,'scheduled_for':when.isoformat(),'digest':digest,'mode':'simulated delivery'})
    return {'ok':True,'scheduled_for':when.isoformat()}

@router.post('/{email_id}/cancel-schedule')
def cancel_schedule(email_id:str,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        email=row(db,"SELECT * FROM demo_emails WHERE id=? AND tenant_id=? AND direction='draft'",(email_id,user['tenant_id']))
        if not email:raise HTTPException(404,'Draft not found.')
        get_rfq(db,user,email['rfq_id'])
        db.execute("UPDATE demo_reply_schedules SET status='cancelled' WHERE email_id=? AND status='scheduled'",(email_id,))
        if email['status']=='scheduled':db.execute("UPDATE demo_emails SET status='approved' WHERE id=?",(email_id,))
        audit(db,user['tenant_id'],user['name'],'email.schedule_cancelled',email['rfq_id'],{'email_id':email_id})
    return {'ok':True}

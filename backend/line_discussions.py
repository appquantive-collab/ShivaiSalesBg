"""Item-specific human instructions and workspace-backed demo employee replies."""
import re
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from .auth import current_user, EDITORS, require
from .db import audit, decode, dump, now, row, rows, transaction, uid
from .domain import available, calculate, candidate_products, get_rfq, invalidate_quote, rfq_lines

router=APIRouter(prefix='/api/rfqs')
CLOSED={'sent','won','lost','cancelled'}

class MessageInput(BaseModel):
    body:str=Field(min_length=1,max_length=4000)
    kind:Literal['auto','question','instruction','concern']='auto'
    request_id:str=Field(default='',max_length=80)

def discussion_rows(db,tenant,rfq_id):
    messages=rows(db,'SELECT d.*,u.name author FROM line_discussions d JOIN users u ON u.id=d.user_id WHERE d.tenant_id=? AND d.rfq_id=? ORDER BY d.created_at,d.id',(tenant,rfq_id))
    for message in messages:
        message['result']=decode(message['result'],{})
        message.pop('request_id',None)
    return messages

def assigned_employee(body):
    text=body.lower()
    if re.search(r'\b(stock|available|availability|bom|buildable|delivery|lead time)\b',text):return 'stock','Ishaan'
    if re.search(r'\b(price|pricing|discount|vat|cost|total|quotation)\b',text):return 'quotation','Nora'
    return 'matching','Arjun'

def infer_kind(body):
    if re.match(r'^\s*(?:please\s+)?(?:can you\s+|could you\s+)?(?:set|change|update|increase|reduce|make|match|find|select|suggest|need)\b',body,re.I):return 'instruction'
    if re.search(r'\b(?:concern|concerned|mismatch|wrong|problem|issue)\b',body,re.I):return 'concern'
    return 'question'

def parsed_changes(body):
    """Apply only explicit supported edits; other free text stays in the thread."""
    changes={};specs={}
    if re.search(r"\b(?:don't|dont|do not|not|never|instead of)\b",body,re.I):return changes,specs
    quantity=re.search(r'\b(?:quantity|qty)\s*(?:should be|must be|to|is|=|:|of)?\s*(-?\d+(?:\.\d+)?)\b',body,re.I)
    if quantity:
        value=float(quantity.group(1))
        if not 0<value<=100000:raise ValueError('Use a quantity above zero and no greater than 100,000.')
        changes['quantity']=value
    for field,words in [('color','colou?r'),('material','material'),('finish','finish'),('dimensions','dimensions')]:
        match=re.search(r'\b(?:'+words+r')\s*(?:should be|must be|to|=|:)\s*([^\n,;.]+)',body,re.I)
        if match:
            value=re.split(r'\s+(?:and|then|also)\s+',match.group(1),flags=re.I)[0].strip()
            if 0<len(value)<=120:specs[field]=value
    return changes,specs

def process_message(db,message_id):
    message=row(db,"SELECT * FROM line_discussions WHERE id=? AND status='queued'",(message_id,))
    if not message:return
    tenant=row(db,'SELECT * FROM tenants WHERE id=?',(message['tenant_id'],))
    settings=decode(tenant['settings'],{})
    employee=row(db,'SELECT * FROM demo_employees WHERE tenant_id=? AND stage=?',(tenant['id'],message['employee_stage']))
    if not settings.get('automation',True) or employee and not employee['active']:return
    actor=row(db,'SELECT id,tenant_id,name,role,active FROM users WHERE id=?',(message['user_id'],))
    result={'mode':'workspace-backed demo','changed_fields':[]};status='answered'
    try:
        if not actor or not actor['active'] or actor['role'] not in EDITORS:raise ValueError('This request needs an active sales team member before it can be acted on.')
        rfq=get_rfq(db,actor,message['rfq_id'])
        line=next((line for line in rfq_lines(db,rfq['id']) if line['id']==message['line_id']),None)
        if not line:raise ValueError('This item is no longer available. Please refresh the enquiry.')
        if not tenant['sample']:
            raise ValueError('Your note is saved. Configure an employee provider for this workspace before automated handling.')
        text=message['body'].lower();reply=[]
        if message['kind']=='instruction':
            if rfq['status'] in CLOSED:raise ValueError('This quotation has already been sent or closed. Your instruction is recorded; create a revision before changing its items.')
            if line['omitted']:raise ValueError('This item is omitted. Restore it before applying instructions.')
            changes,specs=parsed_changes(message['body'])
            if specs:
                changes['specs']=dump({**line['specs'],**specs})
                selected=row(db,'SELECT * FROM products WHERE id=?',(line['product_id'],)) if line['product_id'] else None
                if selected and any(value.casefold() not in selected[key].casefold() for key,value in specs.items() if key in ('color','material','finish')):
                    changes.update(product_id=None,score=0,differences=dump(['Requested specifications changed; select a matching catalogue product.']))
                    reply.append('Cleared the earlier product match because it does not match your updated specification.')
            if re.search(r'\b(match|find|suggest|select)\b',text) and not changes:
                candidates=candidate_products(db,tenant['id'],line['description'])
                if candidates and candidates[0]['score']>=50 and not candidates[0]['differences']:
                    best=candidates[0];changes.update(product_id=best['id'],score=best['score'],differences=dump(best['differences']))
                    reply.append(f"Matched this item to {best['name']} ({best['sku']}).")
            if changes:
                before={key:line.get(key) for key in changes}
                db.execute('UPDATE lines SET '+','.join(key+'=?' for key in changes)+",review='pending' WHERE id=?",(*changes.values(),line['id']))
                invalidate_quote(db,rfq['id'])
                result['changed_fields']=[key for key in changes if key not in ('score','differences')]
                if 'quantity' in changes:reply.append(f"Updated the quantity from {line['quantity']:g} to {changes['quantity']:g}.")
                if specs:reply.append('Updated '+', '.join(f'{key}: {value}' for key,value in specs.items())+'.')
                reply.append('This item needs a fresh review. Regenerate any existing quotation to include these changes.')
                status='applied'
                audit(db,tenant['id'],message['employee_name']+' · Digital Employee','line.instruction_applied',rfq['id'],{'line_id':line['id'],'message_id':message['id'],'before':before,'after':changes,'requested_by':actor['name']})
                line=next(item for item in rfq_lines(db,rfq['id']) if item['id']==line['id'])
            else:
                status='needs_input'
                reply.append('I saved your instruction with this item. To apply a change in this demo, specify the quantity, colour, material, finish or dimensions, or ask me to match the item. For example: “Set quantity to 24” or “Change colour to White”. Other instructions remain visible here for team review.')
        elif message['kind']=='concern':
            if rfq['status'] not in CLOSED:
                db.execute("UPDATE lines SET review='pending' WHERE id=?",(line['id'],));invalidate_quote(db,rfq['id'])
            status='needs_review'
            reply.append('I flagged your concern on this item for review. Your full note stays attached to the requirement; please confirm the resolution before reviewing this item.')
        product=row(db,'SELECT * FROM products WHERE id=? AND tenant_id=?',(line['product_id'],tenant['id'])) if line['product_id'] else None
        if product and (message['employee_stage']=='stock' or 'stock' in text or 'available' in text):
            stock=available(db,product,rfq['id'])
            result['availability']={key:stock[key] for key in ('available','held','buildable','atp','lead_days','limiting','stale')}
            reply.append(f"{product['name']} ({product['sku']}): {stock['available']:g} units available now, {stock['buildable']:g} buildable in {stock['lead_days']} days, and {stock['atp']:g} total available to promise. This item requests {line['quantity']:g}.")
            if line['quantity']>stock['atp']:reply.append('The requested quantity exceeds current availability. A delivery date needs confirmation.')
            if stock['stale']:reply.append('The stock feed is stale; refresh it before confirming availability.')
        elif product and message['employee_stage']=='quotation':
            price=line['price'];priced,_=calculate([{**line,'omitted':False}]);net=priced[0]['total']
            reply.append(f"Current unit price: AED {price/100:,.2f}. Quantity: {line['quantity']:g}. Line discount: {line['discount']/100:g}%. Draft line net before VAT and quotation charges: AED {net/100:,.2f}. Use the quotation pricing service for final totals; no price or approval was changed by this answer.")
        elif product and message['kind']=='question':
            reply.append(f"Selected catalogue item: {product['name']} ({product['sku']}); colour {product['color']}, material {product['material']}, finish {product['finish']}. Requested specifications: "+(', '.join(f'{key}: {value}' for key,value in line['specs'].items() if value) or 'not yet specified')+'.')
            reply.append('If your question needs information outside this catalogue, the team will need to confirm it. You can give a specific item instruction below.')
        if not product:
            candidates=candidate_products(db,tenant['id'],line['description']+' '+message['body'])
            result['suggestions']=[{key:p[key] for key in ('id','name','sku','score','color','material','finish','differences')} for p in candidates]
            reply.append('No product is selected yet. I found catalogue candidates for this item; use Edit line & match to compare their specifications and select the correct product.')
            if message['kind']=='question':status='needs_input'
        response='\n\n'.join(reply)
    except (ValueError,HTTPException) as error:
        status='needs_input';response=str(getattr(error,'detail',error))
    db.execute('UPDATE line_discussions SET status=?,response=?,result=?,updated_at=? WHERE id=?',(status,response,dump(result),now(),message_id))
    audit(db,tenant['id'],message['employee_name']+' · Digital Employee','line.employee_replied',message['rfq_id'],{'line_id':message['line_id'],'message_id':message_id,'status':status,'mode':result['mode']})

def process_pending(db,tenant):
    for item in rows(db,"SELECT id FROM line_discussions WHERE tenant_id=? AND status='queued' ORDER BY created_at LIMIT 20",(tenant['id'],)):
        process_message(db,item['id'])

@router.post('/{rfq_id}/lines/{line_id}/discussion')
def add_message(rfq_id:str,line_id:str,data:MessageInput,user=Depends(current_user)):
    require(user,EDITORS)
    body=data.body.strip()
    if not body:raise HTTPException(422,'Enter a question, instruction or concern.')
    kind=infer_kind(body) if data.kind=='auto' else data.kind
    request_id=data.request_id or uid()
    with transaction() as db:
        rfq=get_rfq(db,user,rfq_id)
        if not row(db,'SELECT id FROM lines WHERE id=? AND rfq_id=?',(line_id,rfq_id)):raise HTTPException(404,'Item not found in this RFQ.')
        existing=row(db,'SELECT * FROM line_discussions WHERE tenant_id=? AND line_id=? AND request_id=?',(user['tenant_id'],line_id,request_id))
        if existing:
            if existing['body']!=body or existing['kind']!=kind:raise HTTPException(409,'This request identifier was already used for another message.')
            return {'id':existing['id'],'existing':True}
        stage,name=assigned_employee(body);mid=uid();stamp=now()
        if kind=='concern' and rfq['status'] not in CLOSED:
            db.execute("UPDATE lines SET review='pending' WHERE id=?",(line_id,))
            invalidate_quote(db,rfq_id)
        db.execute('INSERT INTO line_discussions(id,tenant_id,rfq_id,line_id,user_id,request_id,kind,body,employee_stage,employee_name,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',(mid,user['tenant_id'],rfq_id,line_id,user['id'],request_id,kind,body,stage,name,stamp,stamp))
        audit(db,user['tenant_id'],user['name'],'line.team_message',rfq_id,{'line_id':line_id,'message_id':mid,'kind':kind,'assigned_employee':name})
        process_message(db,mid)
        return {'id':mid,'status':row(db,'SELECT status FROM line_discussions WHERE id=?',(mid,))['status']}

@router.post('/{rfq_id}/lines/{line_id}/discussion/{message_id}/resolve')
def resolve_message(rfq_id:str,line_id:str,message_id:str,user=Depends(current_user)):
    require(user,EDITORS)
    with transaction() as db:
        get_rfq(db,user,rfq_id)
        message=row(db,'SELECT * FROM line_discussions WHERE id=? AND tenant_id=? AND rfq_id=? AND line_id=?',(message_id,user['tenant_id'],rfq_id,line_id))
        if not message:raise HTTPException(404,'Item message not found.')
        if message['status'] not in ('needs_review','needs_input'):raise HTTPException(409,'This message does not need a resolution.')
        db.execute("UPDATE line_discussions SET status='resolved',updated_at=? WHERE id=?",(now(),message_id))
        audit(db,user['tenant_id'],user['name'],'line.concern_addressed',rfq_id,{'line_id':line_id,'message_id':message_id})
    return {'ok':True}

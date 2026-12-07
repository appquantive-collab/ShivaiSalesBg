"""Behavioural checks for the demo's approval, privacy and inventory promises."""
import concurrent.futures
import sqlite3
import pytest
from fastapi.testclient import TestClient

from backend import db as store
from backend.api import app
from backend.domain import calculate, send_sample

@pytest.fixture
def client(tmp_path,monkeypatch):
    monkeypatch.setattr(store,'DATA',tmp_path)
    with TestClient(app) as client:
        yield client

def login(client,role='admin'):
    response=client.post('/api/auth/login',json={'email':role+'@shivai.local','password':'ShivAi@2026!'})
    assert response.status_code==200,response.text
    return response.json()['user']

def make_quote(client,qty=1,product='desk-oak'):
    rid=client.post('/api/rfqs',json={'customer_id':'dubai-design','subject':'Verified test enquiry','body':'','automate':False}).json()['id']
    result=client.post(f'/api/rfqs/{rid}/lines',json={'description':'Exact catalogue product','quantity':qty,'product_id':product,'review':'approved'})
    assert result.status_code==200,result.text
    result=client.post(f'/api/rfqs/{rid}/draft',json={})
    assert result.status_code==200,result.text
    quote=result.json()
    assert client.post(f'/api/rfqs/{rid}/submit',json={}).status_code==200
    assert client.post(f'/api/rfqs/{rid}/approval',json={'quote_id':quote['id']}).status_code==200
    return rid,quote

def test_login_cookie_and_access_guard(client):
    assert client.get('/api/bootstrap').status_code==401
    response=client.post('/api/auth/login',json={'email':'admin@shivai.local','password':'wrong'})
    assert response.status_code==401
    response=client.post('/api/auth/login',json={'email':'admin@shivai.local','password':'ShivAi@2026!'})
    cookie=response.headers['set-cookie'].lower()
    assert 'httponly' in cookie and 'samesite=strict' in cookie
    assert 'password' not in response.json()['user']
    assert client.get('/api/bootstrap').status_code==200
    client.post('/api/auth/logout',json={})
    assert client.get('/api/bootstrap').status_code==401


def test_frontend_proxy_accepts_only_explicitly_trusted_origin(client,monkeypatch):
    monkeypatch.setenv('SHIVAI_ALLOWED_ORIGINS','https://shivai-sales.vercel.app')
    payload={'email':'admin@shivai.local','password':'ShivAi@2026!'}
    assert client.post('/api/auth/login',headers={'Origin':'https://untrusted.example'},json=payload).status_code==403
    assert client.post('/api/auth/login',headers={'Origin':'https://shivai-sales.vercel.app'},json=payload).status_code==200


def test_deployed_demo_origin_default_can_be_replaced(client,monkeypatch):
    payload={'email':'admin@shivai.local','password':'ShivAi@2026!'}
    monkeypatch.delenv('SHIVAI_ALLOWED_ORIGINS',raising=False)
    assert client.post('/api/auth/login',headers={'Origin':'https://shivai-sales.vercel.app'},json=payload).status_code==200
    assert client.post('/api/auth/login',headers={'Origin':'https://untrusted.example'},json=payload).status_code==403
    monkeypatch.setenv('SHIVAI_ALLOWED_ORIGINS','https://another-frontend.example')
    assert client.post('/api/auth/login',headers={'Origin':'https://shivai-sales.vercel.app'},json=payload).status_code==403
    assert client.post('/api/auth/login',headers={'Origin':'https://another-frontend.example'},json=payload).status_code==200

def test_demo_has_four_mailboxes_and_digital_voice_employees(client):
    login(client)
    data=client.get('/api/bootstrap').json()
    assert len(data['mailboxes'])==4
    assert all(box['connected'] for box in data['mailboxes'])
    assert sum(e['kind']=='digital' for e in data['employees'])==5
    assert sum(e['kind']=='voice' for e in data['employees'])==1
    assert data['integrations']['focus']=={'connected':True,'mode':'demo'}

def test_stock_example_is_exact(client):
    login(client)
    product=next(p for p in client.get('/api/bootstrap').json()['products'] if p['sku']=='CHR-101-BK')
    stock=product['availability']
    assert (stock['on_hand'],stock['held'],stock['available'],stock['buildable'],stock['atp'])==(20,8,12,20,32)
    assert stock['limiting']=='Armrest'

def test_pricing_rounds_with_decimal():
    lines,totals=calculate([{'price':1245,'quantity':2.5,'discount':1000}])
    assert lines[0]['gross']==3113
    assert lines[0]['discount_amount']==311
    assert totals['net']==2802 and totals['vat']==140 and totals['total']==2942

def test_send_requires_exact_approval_and_pdf_review(client):
    login(client)
    rid=client.post('/api/rfqs',json={'customer_id':'dubai-design','subject':'Unapproved RFQ','automate':False}).json()['id']
    assert client.post(f'/api/rfqs/{rid}/send',json={'quote_id':'unknown'}).status_code==409
    rid,quote=make_quote(client)
    assert client.post(f'/api/rfqs/{rid}/send',json={'quote_id':quote['id']}).status_code==409
    pdf=client.get(f'/api/rfqs/{rid}/pdf')
    assert pdf.status_code==200 and pdf.content.startswith(b'%PDF')
    first=client.post(f'/api/rfqs/{rid}/send',json={'quote_id':quote['id']})
    assert first.status_code==200,first.text
    second=client.post(f'/api/rfqs/{rid}/send',json={'quote_id':quote['id']})
    assert second.status_code==200
    with store.transaction() as db:
        assert db.execute('SELECT COUNT(*) FROM outbox WHERE quote_id=?',(quote['id'],)).fetchone()[0]==1
        assert db.execute('SELECT COUNT(*) FROM holds WHERE quote_id=?',(quote['id'],)).fetchone()[0]==1

def test_edit_invalidates_approval(client):
    login(client)
    rid,quote=make_quote(client)
    client.get(f'/api/rfqs/{rid}/pdf')
    detail=client.get(f'/api/rfqs/{rid}').json();line=detail['lines'][0]
    update=client.put(f"/api/rfqs/{rid}/lines/{line['id']}",json={'description':line['description'],'quantity':2,'product_id':'desk-oak','review':'approved'})
    assert update.status_code==200
    assert client.post(f'/api/rfqs/{rid}/send',json={'quote_id':quote['id']}).status_code==409
    new=client.post(f'/api/rfqs/{rid}/draft',json={}).json()
    assert new['version']==2 and new['status']=='draft'
    assert client.post(f'/api/rfqs/{rid}/send',json={'quote_id':new['id']}).status_code==409

def test_executive_cannot_approve_and_management_cannot_edit(client):
    login(client,'sales')
    assert client.post('/api/rfqs/rfq-2/approval',json={'quote_id':'whatever'}).status_code==403
    assert client.get('/api/rfqs/rfq-1').status_code==403
    login(client,'management')
    assert client.post('/api/rfqs',json={'customer_id':'dubai-design','subject':'Forbidden','automate':False}).status_code==403
    assert client.get('/api/analytics').status_code==200

def test_competing_holds_never_oversell(client):
    actor=login(client)
    pairs=[make_quote(client,20,'chair-mesh') for _ in range(2)]
    for rid,_ in pairs:client.get(f'/api/rfqs/{rid}/pdf')
    def send(pair):
        rid,quote=pair
        try:
            with store.transaction() as db:send_sample(db,actor,rid,quote['id'])
            return 'sent'
        except Exception:return 'shortage'
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(send,pairs))
    assert sorted(results)==['sent','shortage']
    product=next(p for p in client.get('/api/bootstrap').json()['products'] if p['id']=='chair-mesh')
    assert product['availability']['atp']==12

def test_revision_replaces_hold_without_double_reserving(client):
    login(client)
    rid,q=make_quote(client,30,'chair-mesh')
    client.get(f'/api/rfqs/{rid}/pdf')
    assert client.post(f'/api/rfqs/{rid}/send',json={'quote_id':q['id']}).status_code==200
    line=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    assert client.put(f"/api/rfqs/{rid}/lines/{line['id']}",json={'description':line['description'],'quantity':25,'product_id':'chair-mesh','review':'approved'}).status_code==200
    new=client.post(f'/api/rfqs/{rid}/draft',json={}).json()
    assert client.post(f'/api/rfqs/{rid}/submit',json={}).status_code==200
    assert client.post(f'/api/rfqs/{rid}/approval',json={'quote_id':new['id']}).status_code==200
    client.get(f'/api/rfqs/{rid}/pdf')
    assert client.post(f'/api/rfqs/{rid}/send',json={'quote_id':new['id']}).status_code==200
    with store.transaction() as db:
        total=db.execute("SELECT SUM(quantity) FROM holds WHERE quote_id IN (SELECT id FROM quotes WHERE rfq_id=?) AND status='active'",(rid,)).fetchone()[0]
        assert total==25

def test_email_to_rfq_is_idempotent_and_prepares(client):
    login(client)
    emails=client.get('/api/demo/emails').json()
    email=next(e for e in emails if e['classification']=='RFQ' and not e['rfq_id'])
    first=client.post(f"/api/demo/emails/{email['id']}/process",json={})
    assert first.status_code==200,first.text
    rid=first.json()['rfq_id']
    detail=client.get('/api/rfqs/'+rid).json()
    assert len(detail['lines'])==2 and detail['quote']
    assert detail['status']=='needs_review'
    second=client.post(f"/api/demo/emails/{email['id']}/process",json={}).json()
    assert second['rfq_id']==rid and second['existing']
    assert client.get('/api/bootstrap').json()['employee_runs']

def test_voice_clarification_requires_review_and_invalidates_quote(client):
    login(client)
    voice=next(e for e in client.get('/api/bootstrap').json()['employees'] if e['kind']=='voice')
    run=client.post(f"/api/demo/employees/{voice['id']}/run",json={'rfq_id':'rfq-3'}).json()
    assert run['result']['mode']=='simulated_voice' and len(run['result']['transcript'])==6
    result=client.post(f"/api/demo/runs/{run['id']}/apply-clarification",json={})
    assert result.status_code==200,result.text
    detail=client.get('/api/rfqs/rfq-3').json()
    assert detail['lines'][0]['specs']['color']=='Cream'
    assert detail['quote']['status']=='outdated'

def test_followup_cannot_send_without_current_text_approval(client):
    login(client)
    employee=next(e for e in client.get('/api/bootstrap').json()['employees'] if e['stage']=='followup')
    run=client.post(f"/api/demo/employees/{employee['id']}/run",json={'rfq_id':'rfq-2'}).json()
    eid=run['result']['draft_id']
    assert client.post(f'/api/demo/drafts/{eid}/send',json={}).status_code==409
    assert client.post(f'/api/demo/drafts/{eid}/approve',json={}).status_code==200
    assert client.put(f'/api/demo/drafts/{eid}',json={'body':'A revised status update.'}).status_code==200
    assert client.post(f'/api/demo/drafts/{eid}/send',json={}).status_code==409
    client.post(f'/api/demo/drafts/{eid}/approve',json={})
    assert client.post(f'/api/demo/drafts/{eid}/send',json={}).status_code==200

def test_focus_arrival_preserves_holds_and_changes_availability(client):
    login(client)
    result=client.post('/api/demo/focus/stock-arrival',json={'product_id':'chair-mesh','quantity':10})
    assert result.status_code==200
    p=next(p for p in client.get('/api/bootstrap').json()['products'] if p['id']=='chair-mesh')
    assert p['availability']['on_hand']==30 and p['availability']['held']==8 and p['availability']['atp']==42

def test_catalogue_import_is_atomic_and_validated(client):
    login(client)
    result=client.post('/api/catalogue/import',files={'file':('products.csv',b'sku,name,price,stock\nTEST-1,Valid,12.50,5\nTEST-2,Invalid,-1,3','text/csv')})
    assert result.status_code==422
    assert not any(p['sku']=='TEST-1' for p in client.get('/api/bootstrap').json()['products'])

def test_private_workspace_is_isolated(client):
    login(client)
    response=client.post('/api/auth/signup',json={'name':'Another owner','company':'Private company','email':'owner@private.example','password':'SecureExample@123'})
    assert response.status_code==200
    data=client.get('/api/bootstrap').json()
    assert not data['workspace']['sample'] and not data['products'] and not data['rfqs']
    assert client.get('/api/rfqs/rfq-1').status_code==404
    assert client.get('/api/demo/emails').status_code==403

def test_audit_cannot_be_overwritten(client):
    login(client)
    with pytest.raises(sqlite3.IntegrityError):
        with store.transaction() as db:db.execute("UPDATE audit SET actor='tampered'")

def test_operation_estimates_account_for_parallel_work_and_employee_queues(client):
    login(client)
    state=client.get('/api/bootstrap').json()['operations']
    assert state['mode']=='demo' and len(state['rfqs'])==3
    assert len(state['employees'])==6
    assert state['total_effort_seconds']>state['all_ready_seconds']>state['next_ready_seconds']>0
    assert all(r['total_seconds']==540 for r in state['rfqs'])
    nora=next(e for e in state['employees'] if e['name']=='Nora')
    assert nora['status']=='working' and nora['rfq_id']
    before={r['rfq_id']:r['stage'] for r in state['rfqs']}
    result=client.post('/api/demo/operations/advance',json={'seconds':120})
    assert result.status_code==200
    after=client.get('/api/bootstrap').json()['operations']
    assert any(r['stage']!=before.get(r['rfq_id']) for r in after['rfqs'])

def test_pausing_automation_freezes_demo_estimates(client):
    login(client)
    assert client.post('/api/settings',json={'automation':False}).status_code==200
    before=client.get('/api/bootstrap').json()['operations']
    after=client.get('/api/bootstrap').json()['operations']
    assert before['paused'] and after['paused']
    assert before['total_effort_seconds']==after['total_effort_seconds']
    assert client.post('/api/demo/operations/advance',json={'seconds':120}).status_code==409


def test_executive_dashboard_only_exposes_assigned_preparation_work(client):
    login(client)
    all_work=client.get('/api/bootstrap').json()['operations']['rfqs']
    assert len(all_work)==3
    login(client,'sales')
    data=client.get('/api/bootstrap').json()
    own={r['id'] for r in data['rfqs']}
    assert all(r['rfq_id'] in own for r in data['operations']['rfqs'])
    assert len(data['operations']['rfqs'])<len(all_work)
    assert all(e['rfq_id'] is None or e['rfq_id'] in own for e in data['operations']['employees'])
    assert all(j['rfq_id'] in own for j in data['jobs'])
    assert all(r['rfq_id'] in own for r in data['employee_runs'])


def test_batches_repeat_once_after_completion_and_respect_pause(client):
    login(client)
    before=client.get('/api/bootstrap').json()['operations']
    assert before['auto_repeat']
    with store.transaction() as db:db.execute("UPDATE demo_operations SET status='completed'")
    after=client.get('/api/bootstrap').json()['operations']
    assert len(after['rfqs'])==3 and not ({r['id'] for r in before['rfqs']}&{r['id'] for r in after['rfqs']})
    assert {r['id'] for r in client.get('/api/bootstrap').json()['operations']['rfqs']}=={r['id'] for r in after['rfqs']}
    assert client.post('/api/demo/operations/auto-repeat',json={'enabled':False}).status_code==200
    with store.transaction() as db:db.execute("UPDATE demo_operations SET status='completed'")
    assert not client.get('/api/bootstrap').json()['operations']['rfqs']
    client.post('/api/settings',json={'automation':False})
    client.post('/api/demo/operations/auto-repeat',json={'enabled':True})
    assert not client.get('/api/bootstrap').json()['operations']['rfqs']


def test_followup_replies_are_prepared_once_and_linked_to_each_message(client):
    login(client)
    emails=client.get('/api/demo/emails').json()
    sources=[e for e in emails if e['classification']=='Follow-up' and e['direction']=='received']
    assert len(sources)==2
    replies=[e for e in emails if e.get('source_email_id')]
    assert len(replies)==2 and all(e['status']=='draft' for e in replies)
    assert {e['source_email_id'] for e in replies}=={e['id'] for e in sources}
    assert len([e for e in client.get('/api/demo/emails').json() if e.get('source_email_id')])==2


def test_scheduled_reply_requires_approval_and_edits_cancel_the_schedule(client):
    from datetime import datetime,timedelta,timezone
    login(client)
    email=next(e for e in client.get('/api/demo/emails').json() if e.get('source_email_id'))
    route=f"/api/demo/drafts/{email['id']}"
    when={'scheduled_for':(datetime.now(timezone.utc)+timedelta(minutes=15)).isoformat()}
    assert client.post(route+'/schedule',json=when).status_code==409
    client.post(route+'/approve',json={})
    assert client.post(route+'/schedule',json={'scheduled_for':'2020-01-01T00:00:00+00:00'}).status_code==422
    assert client.post(route+'/schedule',json=when).status_code==200
    assert client.post(route+'/send',json={}).status_code==409
    assert client.put(route,json={'body':'Edited reply for review.'}).status_code==200
    with store.transaction() as db:
        assert db.execute('SELECT status FROM demo_reply_schedules WHERE email_id=?',(email['id'],)).fetchone()[0]=='cancelled'
    assert client.post(route+'/schedule',json=when).status_code==409


def test_scheduled_delivery_defers_while_paused_and_runs_once(client):
    from datetime import datetime,timedelta,timezone
    from backend.followups import deliver_due_replies
    login(client)
    email=next(e for e in client.get('/api/demo/emails').json() if e.get('source_email_id'))
    route=f"/api/demo/drafts/{email['id']}"
    due=datetime.now(timezone.utc)+timedelta(minutes=2)
    client.post(route+'/approve',json={})
    client.post(route+'/schedule',json={'scheduled_for':due.isoformat()})
    client.post('/api/settings',json={'automation':False})
    with store.transaction() as db:
        tenant=dict(db.execute('SELECT * FROM tenants WHERE id=?',(email['tenant_id'],)).fetchone())
        deliver_due_replies(db,tenant,due+timedelta(seconds=1))
        assert db.execute('SELECT status FROM demo_emails WHERE id=?',(email['id'],)).fetchone()[0]=='scheduled'
    client.post('/api/settings',json={'automation':True})
    with store.transaction() as db:
        tenant=dict(db.execute('SELECT * FROM tenants WHERE id=?',(email['tenant_id'],)).fetchone())
        deliver_due_replies(db,tenant,due+timedelta(seconds=1));deliver_due_replies(db,tenant,due+timedelta(seconds=2))
        assert db.execute('SELECT status FROM demo_emails WHERE id=?',(email['id'],)).fetchone()[0]=='sent'
        assert db.execute("SELECT COUNT(*) FROM audit WHERE action='email.scheduled_reply_simulated' AND entity=?",(email['rfq_id'],)).fetchone()[0]==1


def test_item_question_is_saved_only_on_its_item_and_uses_stock_data(client):
    login(client)
    rid,quote=make_quote(client,qty=2)
    line=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    result=client.post(f"/api/rfqs/{rid}/lines/{line['id']}/discussion",json={'body':'How many are available in stock?','request_id':'stock-question'})
    assert result.status_code==200 and result.json()['status']=='answered'
    detail=client.get(f'/api/rfqs/{rid}').json()
    note=detail['lines'][0]['discussion'][0]
    assert note['employee_name']=='Ishaan' and note['result']['availability']['atp']>=0
    assert note['body']=='How many are available in stock?' and note['response']
    assert detail['lines'][0]['quantity']==2 and detail['quote']['status']=='approved'
    other=client.get('/api/rfqs/rfq-1').json()
    assert all(not item['discussion'] for item in other['lines'])


def test_item_instruction_updates_quantity_once_and_invalidates_approval(client):
    login(client)
    rid,quote=make_quote(client,qty=2)
    line=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    url=f"/api/rfqs/{rid}/lines/{line['id']}/discussion"
    payload={'body':'Please set quantity to 24','request_id':'quantity-24'}
    first=client.post(url,json=payload);assert first.status_code==200 and first.json()['status']=='applied'
    second=client.post(url,json=payload);assert second.json()['id']==first.json()['id'] and second.json()['existing']
    assert client.post(url,json={**payload,'body':'Set quantity to 48'}).status_code==409
    detail=client.get(f'/api/rfqs/{rid}').json()
    assert detail['lines'][0]['quantity']==24 and detail['lines'][0]['review']=='pending'
    assert detail['quote']['status']=='outdated' and len(detail['lines'][0]['discussion'])==1
    assert client.post(f'/api/rfqs/{rid}/send',json={'quote_id':quote['id']}).status_code==409


def test_specification_instruction_clears_a_conflicting_product_match(client):
    login(client)
    rid,_=make_quote(client)
    line=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    response=client.post(f"/api/rfqs/{rid}/lines/{line['id']}/discussion",json={'body':'Change colour to White','kind':'instruction'})
    assert response.status_code==200 and response.json()['status']=='applied'
    updated=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    assert updated['specs']['color']=='White' and updated['product_id'] is None
    assert 'Cleared' in updated['discussion'][0]['response'] and updated['review']=='pending'


def test_item_concern_is_flagged_even_while_automation_is_paused(client):
    login(client)
    rid,_=make_quote(client)
    line=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    client.post('/api/settings',json={'automation':False})
    url=f"/api/rfqs/{rid}/lines/{line['id']}/discussion"
    response=client.post(url,json={'kind':'concern','body':'The finish seems wrong for this room.'})
    assert response.json()['status']=='queued'
    detail=client.get(f'/api/rfqs/{rid}').json()
    assert detail['lines'][0]['review']=='pending' and detail['quote']['status']=='outdated'
    client.post('/api/settings',json={'automation':True})
    from backend.line_discussions import process_pending
    with store.transaction() as db:
        tenant=dict(db.execute('SELECT * FROM tenants WHERE id=?',(detail['tenant_id'],)).fetchone())
        process_pending(db,tenant);process_pending(db,tenant)
    note=client.get(f'/api/rfqs/{rid}').json()['lines'][0]['discussion'][0]
    assert note['status']=='needs_review' and note['response']
    assert client.post(url+'/'+note['id']+'/resolve',json={}).status_code==200
    assert client.get(f'/api/rfqs/{rid}').json()['lines'][0]['discussion'][0]['status']=='resolved'


def test_item_messages_reject_wrong_item_and_non_owner_or_readonly_user(client):
    login(client)
    rid,_=make_quote(client)
    line=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    assert client.post(f"/api/rfqs/rfq-1/lines/{line['id']}/discussion",json={'body':'Check this item'}).status_code==404
    login(client,'sales')
    assert client.post(f"/api/rfqs/{rid}/lines/{line['id']}/discussion",json={'body':'Check this item'}).status_code==403
    login(client,'management')
    assert client.post(f"/api/rfqs/{rid}/lines/{line['id']}/discussion",json={'body':'Set quantity to 99'}).status_code==403


def test_unsupported_or_negated_item_instructions_do_not_change_the_quote(client):
    login(client)
    rid,_=make_quote(client,qty=2)
    line=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    url=f"/api/rfqs/{rid}/lines/{line['id']}/discussion"
    for body in ['Set quantity to -5','Do not change quantity to 99','Set price to 1']:
        response=client.post(url,json={'body':body,'kind':'instruction'})
        assert response.status_code==200 and response.json()['status']=='needs_input'
    detail=client.get(f'/api/rfqs/{rid}').json()
    assert detail['lines'][0]['quantity']==2 and detail['quote']['status']=='approved'
    assert detail['lines'][0]['price_override'] is None


def test_employee_can_match_an_unmatched_item_from_its_context(client):
    login(client)
    rid=client.post('/api/rfqs',json={'customer_id':'dubai-design','subject':'Item discussion example','automate':False}).json()['id']
    client.post(f'/api/rfqs/{rid}/lines',json={'description':'Forma Executive Desk','quantity':2})
    line=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    url=f"/api/rfqs/{rid}/lines/{line['id']}/discussion"
    assert client.post(url,json={'body':'What product matches this item?','kind':'question'}).json()['status']=='needs_input'
    assert client.post(url,json={'body':'Please match this item'}).json()['status']=='applied'
    line=client.get(f'/api/rfqs/{rid}').json()['lines'][0]
    assert line['product_id']=='desk-oak' and line['review']=='pending' and len(line['discussion'])==2

def test_managers_can_add_edit_and_remove_custom_employees(client):
    login(client)
    payload={'name':'Leila','title':'Tender Briefing Specialist','description':'Prepares read-only RFQ briefings for the sales owner.','kind':'digital','stage':'general','color':'green','tools':['rfq.read',' briefing.write ','rfq.read','']}
    created=client.post('/api/demo/employees',json=payload)
    assert created.status_code==200,created.text
    eid=created.json()['id']
    leila=next(e for e in client.get('/api/bootstrap').json()['employees'] if e['id']==eid)
    assert leila['custom']==1 and leila['tools']==['rfq.read','briefing.write']
    assert client.post('/api/demo/employees',json={**payload,'name':'leila'}).status_code==409
    run=client.post(f'/api/demo/employees/{eid}/run',json={'rfq_id':'rfq-1'})
    assert run.status_code==200,run.text
    assert 'briefing' in run.json()['result']
    assert client.put(f'/api/demo/employees/{eid}',json={**payload,'name':'Leila Haddad','stage':'stock'}).status_code==200
    report=client.get(f'/api/demo/employees/{eid}/report').json()
    assert report['employee']['name']=='Leila Haddad' and report['employee']['stage']=='stock'
    assert report['totals']['tasks']==1 and report['totals']['rfqs']==1 and len(report['daily'])==14
    assert client.delete(f'/api/demo/employees/{eid}').status_code==200
    assert client.get(f'/api/demo/employees/{eid}/report').status_code==404

def test_builtin_employees_keep_identity_and_cannot_be_removed(client):
    login(client)
    maya=next(e for e in client.get('/api/bootstrap').json()['employees'] if e['name']=='Maya')
    base={k:maya[k] for k in ('name','title','description','kind','stage','color','tools')}
    assert client.put(f"/api/demo/employees/{maya['id']}",json={**base,'title':'Senior RFQ Intake Specialist'}).status_code==200
    assert client.put(f"/api/demo/employees/{maya['id']}",json={**base,'name':'Mia'}).status_code==409
    assert client.put(f"/api/demo/employees/{maya['id']}",json={**base,'stage':'stock'}).status_code==409
    assert client.delete(f"/api/demo/employees/{maya['id']}").status_code==409
    report=client.get(f"/api/demo/employees/{maya['id']}/report?days=30").json()
    assert report['employee']['title']=='Senior RFQ Intake Specialist' and len(report['daily'])==30 and report['totals']['actions']>0

def test_only_managers_change_employees_and_executives_see_own_report_data(client):
    login(client,'sales')
    payload={'name':'Omar AI','title':'Helper','description':'A helper that should not be created.','tools':[]}
    assert client.post('/api/demo/employees',json=payload).status_code==403
    maya=next(e for e in client.get('/api/bootstrap').json()['employees'] if e['name']=='Maya')
    report=client.get(f"/api/demo/employees/{maya['id']}/report")
    assert report.status_code==200
    own={r['id'] for r in client.get('/api/bootstrap').json()['rfqs']}
    assert all(r['rfq_id'] in own for r in report.json()['rfqs'])

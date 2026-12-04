import hashlib
import math
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from fastapi import HTTPException
from .db import audit, decode, dump, now, row, rows, uid

def fail(message, status=409):
    raise HTTPException(status, message)

def money(value):
    return int(Decimal(str(value)).quantize(Decimal('1'), rounding=ROUND_HALF_UP))

def expire_holds(db, tenant):
    expired = rows(db, "SELECT id,quote_id FROM holds WHERE tenant_id=? AND status='active' AND expires<?", (tenant, now()))
    for hold in expired:
        db.execute("UPDATE holds SET status='expired',reason='Quotation validity elapsed' WHERE id=?", (hold['id'],))
        audit(db, tenant, 'Scheduler', 'hold.expired', hold['quote_id'], {'hold_id': hold['id']})

def component_free(db, tenant, exclude_rfq=None):
    free = {r['sku']: float(r['stock'] - r['allocated']) for r in rows(db, 'SELECT * FROM components WHERE tenant_id=?', (tenant,))}
    for hold in rows(db, "SELECT h.*,q.rfq_id FROM holds h JOIN quotes q ON q.id=h.quote_id WHERE h.tenant_id=? AND h.status IN ('active','confirmed')", (tenant,)):
        if hold['rfq_id'] == exclude_rfq:
            continue
        for sku, qty in decode(hold['components'], {}).items():
            free[sku] = free.get(sku, 0) - qty
    return free

def available(db, product, exclude_rfq=None, component_pool=None):
    holds = rows(db, "SELECT h.*,q.rfq_id,c.name customer,r.number rfq_number FROM holds h JOIN quotes q ON q.id=h.quote_id JOIN rfqs r ON r.id=q.rfq_id JOIN customers c ON c.id=r.customer_id WHERE h.product_id=? AND h.status IN ('active','confirmed')", (product['id'],))
    holds = [h for h in holds if h['rfq_id'] != exclude_rfq]
    held = sum(h['finished'] for h in holds)
    finished = max(0, product['stock'] - product['allocated'] - held)
    pool = component_pool if component_pool is not None else component_free(db, product['tenant_id'], exclude_rfq)
    bom = decode(product['bom'], [])
    breakdown = []
    for component in bom:
        needed = Decimal(str(component['per'])) * (1 + Decimal(str(component.get('scrap', 0))))
        count = max(0, math.floor(Decimal(str(pool.get(component['sku'], 0))) / needed))
        detail = row(db, 'SELECT name,unit FROM components WHERE tenant_id=? AND sku=?', (product['tenant_id'], component['sku'])) or {}
        breakdown.append({**component, **detail, 'available': pool.get(component['sku'], 0), 'possible': count})
    buildable = min((c['possible'] for c in breakdown), default=0)
    limiting = next((c.get('name', c['sku']) for c in breakdown if c['possible'] == buildable), None)
    return {'on_hand': product['stock'], 'allocated': product['allocated'], 'held': held, 'available': finished,
        'buildable': buildable, 'atp': finished + buildable, 'limiting': limiting, 'lead_days': product['lead_days'],
        'components': breakdown, 'holders': [{k: h[k] for k in ('id','customer','rfq_number','quantity','expires','rfq_id')} for h in holds],
        'synced_at': product['synced_at'], 'has_bom': bool(bom),
        'stale': (datetime.now(timezone.utc) - datetime.fromisoformat(product['synced_at'])).total_seconds() > 7200}

def get_rfq(db, user, rfq_id):
    rfq = row(db, 'SELECT r.*,c.name customer,c.email customer_email,c.contact contact,c.address customer_address,u.name owner FROM rfqs r JOIN customers c ON c.id=r.customer_id JOIN users u ON u.id=r.owner_id WHERE r.id=? AND r.tenant_id=?', (rfq_id, user['tenant_id']))
    if not rfq:
        fail('RFQ not found.', 404)
    if user['role'] == 'sales_executive' and rfq['owner_id'] != user['id']:
        fail('This RFQ is assigned to another team member.', 403)
    return rfq

def rfq_lines(db, rfq_id):
    lines = rows(db, 'SELECT l.*,p.name product_name,p.sku,p.price catalogue_price,p.kind,p.color product_color FROM lines l LEFT JOIN products p ON p.id=l.product_id WHERE l.rfq_id=? ORDER BY l.position', (rfq_id,))
    for line in lines:
        for key, default in [('specs', {}), ('source', {}), ('differences', [])]:
            line[key] = decode(line[key], default)
        line['price'] = line['price_override'] if line['price_override'] is not None else line['catalogue_price']
    return lines

def latest_quote(db, rfq_id):
    quote = row(db, 'SELECT * FROM quotes WHERE rfq_id=? ORDER BY version DESC LIMIT 1', (rfq_id,))
    if quote:
        quote['lines'] = decode(quote['lines'], [])
        quote['totals'] = decode(quote['totals'], {})
        quote['approvals'] = rows(db, 'SELECT a.*,u.name actor FROM approvals a JOIN users u ON u.id=a.user_id WHERE quote_id=? ORDER BY a.at DESC', (quote['id'],))
    return quote

def calculate(lines, vat_bps=500, delivery=0, installation=0):
    output, subtotal, discount = [], 0, 0
    for line in lines:
        if line.get('omitted'):
            continue
        price, qty = line.get('price'), line['quantity']
        if price is None or qty <= 0:
            fail('Every included line needs a product, price, and positive quantity before a quotation can be created.')
        if not 0 <= line.get('discount', 0) <= 10000:
            fail('Line discount must be between 0 and 100%.', 422)
        gross = money(Decimal(price) * Decimal(str(qty)))
        reduction = money(Decimal(gross) * Decimal(line.get('discount', 0)) / 10000)
        subtotal += gross
        discount += reduction
        output.append({**line, 'gross': gross, 'discount_amount': reduction, 'total': gross - reduction})
    taxable = subtotal - discount + delivery + installation
    vat = money(Decimal(taxable) * Decimal(vat_bps) / 10000)
    return output, {'subtotal': subtotal, 'discount': discount, 'delivery': delivery, 'installation': installation,
        'net': taxable, 'vat': vat, 'vat_bps': vat_bps, 'total': taxable + vat}

def draft_quote(db, user, rfq_id, validity_days=30, delivery=0, installation=0):
    rfq = get_rfq(db, user, rfq_id)
    lines = rfq_lines(db, rfq_id)
    if not lines or not any(not l['omitted'] for l in lines):
        fail('Add at least one included requirement first.')
    for line in lines:
        if not line['omitted'] and (not line['product_id'] or line['quantity'] <= 0):
            fail('Resolve missing products and quantities before creating the quotation.')
    settings = decode(row(db, 'SELECT settings FROM tenants WHERE id=?', (user['tenant_id'],))['settings'], {})
    snapshot, totals = calculate(lines, settings.get('vat_bps', 500), delivery, installation)
    prior = latest_quote(db, rfq_id)
    version = prior['version'] + 1 if prior else 1
    validity_days = max(1, min(30, validity_days))
    valid_date = (datetime.now(timezone.utc) + timedelta(days=validity_days)).date().isoformat()
    digest = hashlib.sha256(dump({'lines': snapshot, 'totals': totals, 'valid_until': valid_date}).encode()).hexdigest()
    if prior and prior['digest'] == digest and prior['status'] not in ('outdated','rejected','superseded'):
        return prior
    qid = uid()
    if prior and prior['status'] not in ('sent', 'won', 'lost'):
        db.execute("UPDATE quotes SET status='superseded' WHERE id=?", (prior['id'],))
    db.execute('INSERT INTO quotes(id,tenant_id,rfq_id,number,version,status,lines,totals,digest,valid_until,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
        (qid, user['tenant_id'], rfq_id, rfq['number'].replace('RFQ', 'QT'), version, 'draft', dump(snapshot), dump(totals), digest, valid_date, now()))
    db.execute("UPDATE rfqs SET status='needs_review' WHERE id=?", (rfq_id,))
    audit(db, user['tenant_id'], user['name'], 'quotation.drafted', rfq_id, {'quote_id': qid, 'version': version, 'total': totals['total']})
    return latest_quote(db, rfq_id)

def invalidate_quote(db, rfq_id):
    current = latest_quote(db, rfq_id)
    if current and current['status'] not in ('sent', 'won', 'lost'):
        db.execute("UPDATE quotes SET status='outdated' WHERE id=?", (current['id'],))
    db.execute("UPDATE rfqs SET status='needs_review' WHERE id=?", (rfq_id,))

def submit_quote(db, user, rfq_id):
    quote = latest_quote(db, rfq_id)
    if not quote or quote['status'] != 'draft':
        fail('Create a current draft quotation before submitting it.')
    lines = rfq_lines(db, rfq_id)
    if any(l['review'] != 'approved' and not l['omitted'] for l in lines):
        fail('Review every included line before submitting for approval.')
    db.execute("UPDATE quotes SET status='awaiting_approval' WHERE id=?", (quote['id'],))
    db.execute("UPDATE rfqs SET status='awaiting_approval' WHERE id=?", (rfq_id,))
    audit(db, user['tenant_id'], user['name'], 'quotation.submitted', rfq_id, {'quote_id': quote['id'], 'version': quote['version']})

def approve_quote(db, user, rfq_id, quote_id, decision='approved', comment=''):
    get_rfq(db, user, rfq_id)
    quote = latest_quote(db, rfq_id)
    if not quote or quote['id'] != quote_id or quote['status'] != 'awaiting_approval':
        fail('This quotation has changed or is no longer awaiting approval. Refresh to review the latest version.')
    if decision not in ('approved', 'rejected'):
        fail('Choose approve or request changes.', 422)
    if user['role'] not in ('administrator', 'sales_manager'):
        fail('A sales manager or administrator must approve quotations.', 403)
    if decision == 'rejected' and not comment.strip():
        fail('Explain the changes needed.', 422)
    db.execute('INSERT INTO approvals VALUES(?,?,?,?,?,?,?)', (uid(), quote_id, user['id'], decision, comment, quote['digest'], now()))
    db.execute('UPDATE quotes SET status=? WHERE id=?', (decision, quote_id))
    db.execute('UPDATE rfqs SET status=? WHERE id=?', ('ready_to_send' if decision == 'approved' else 'needs_review', rfq_id))
    audit(db, user['tenant_id'], user['name'], f'quotation.{decision}', rfq_id, {'quote_id': quote_id, 'comment': comment, 'version': quote['version']})

def allocate_quote(db, user, quote):
    # BEGIN IMMEDIATE serializes allocation, including shared components, in this local deployment.
    # Exclude the old version of this RFQ so replacements reserve only their new net requirement.
    tenant, rfq_id = user['tenant_id'], quote['rfq_id']
    pool = component_free(db, tenant, rfq_id)
    finished_pool, proposed = {}, []
    for line in quote['lines']:
        if line.get('omitted'):
            continue
        product = row(db, 'SELECT * FROM products WHERE id=? AND tenant_id=?', (line['product_id'], tenant))
        if not product:
            fail('A selected product is no longer available.')
        stock = available(db, product, rfq_id, pool)
        if stock['stale']:
            fail(f"Refresh stock before sending: {product['sku']} is more than two hours old.")
        free = finished_pool.get(product['id'], stock['available'])
        finished = min(line['quantity'], free)
        built = line['quantity'] - finished
        components = {}
        bom = decode(product['bom'], [])
        if built and not bom:
            fail(f"Insufficient availability for {product['name']}: {free:g} available, {line['quantity']:g} requested. Split the quantity or select another product.")
        for part in bom:
            needed = float(Decimal(str(built)) * Decimal(str(part['per'])) * (1 + Decimal(str(part.get('scrap', 0)))))
            if pool.get(part['sku'], 0) + 0.000001 < needed:
                fail(f"Insufficient component stock for {product['name']}. Reduce the quantity or flag procurement.")
            components[part['sku']] = needed
            pool[part['sku']] = pool.get(part['sku'], 0) - needed
        finished_pool[product['id']] = free - finished
        proposed.append({'product_id': product['id'], 'quantity': line['quantity'], 'finished': finished, 'built': built, 'components': components})
    return proposed

def send_sample(db, user, rfq_id, quote_id):
    rfq = get_rfq(db, user, rfq_id)
    tenant = row(db, 'SELECT * FROM tenants WHERE id=?', (user['tenant_id'],))
    if not tenant['sample']:
        fail('Live mail delivery is not configured. Connect a verified mailbox and dispatch adapter before sending.', 503)
    quote = latest_quote(db, rfq_id)
    prior_send = row(db, 'SELECT * FROM outbox WHERE quote_id=?', (quote_id,))
    if prior_send and quote and quote['id'] == quote_id:
        return {'message': 'This quotation was already simulated. No duplicate was created.', 'id': prior_send['id']}
    if not quote or quote['id'] != quote_id or quote['status'] != 'approved':
        fail('Only the latest approved quotation can be sent.')
    approval = row(db, "SELECT * FROM approvals WHERE quote_id=? AND decision='approved' AND digest=?", (quote_id, quote['digest']))
    if not approval:
        fail('Recorded approval for this exact version is required.', 403)
    review = row(db, 'SELECT * FROM pdf_reviews WHERE quote_id=? AND user_id=? AND digest=?', (quote_id, user['id'], quote['digest']))
    if not review:
        fail('Open and review the PDF for this version before sending.')
    if quote['valid_until'] < datetime.now(timezone.utc).date().isoformat():
        fail('This quotation has expired. Create and approve a new version.')
    allocations = allocate_quote(db, user, quote)
    # Durable local outbox and reservations commit in a single transaction. No email is transmitted.
    db.execute("UPDATE holds SET status='released',reason='Superseded by quotation revision' WHERE quote_id IN (SELECT id FROM quotes WHERE rfq_id=?) AND status IN ('active','confirmed')", (rfq_id,))
    expiry = quote['valid_until'] + 'T19:59:59.999999+00:00'  # 23:59:59 Asia/Dubai
    for hold in allocations:
        db.execute('INSERT INTO holds VALUES(?,?,?,?,?,?,?,?,?,?,?,?)', (uid(), user['tenant_id'], quote_id, hold['product_id'], hold['quantity'], hold['finished'], hold['built'], dump(hold['components']), 'active', expiry, now(), None))
    oid = uid()
    db.execute('INSERT INTO outbox VALUES(?,?,?,?,?,?,?,?)', (oid, user['tenant_id'], quote_id, rfq['customer_email'], f"Quotation {quote['number']} for {rfq['subject']}", 'simulated', f'local-{oid}', now()))
    box=row(db,'SELECT * FROM demo_mailboxes WHERE tenant_id=? ORDER BY name LIMIT 1',(user['tenant_id'],))
    if box:
        body=f"Hello {rfq['contact'].split(' ')[0]},\n\nPlease find your reviewed quotation {quote['number']} (version {quote['version']}) for {rfq['subject']}.\n\nTotal including VAT: AED {quote['totals']['total']/100:,.2f}\nValid until: {quote['valid_until']}\n\nThank you for the opportunity.\nLibero Sales Team\n\n[Demo delivery: no external email was transmitted.]"
        db.execute('INSERT INTO demo_emails(id,tenant_id,mailbox_id,rfq_id,sender,sender_email,subject,body,received_at,classification,is_read,direction,status,approval_digest,approved_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',(uid(),user['tenant_id'],box['id'],rfq_id,'Libero Sales Team',box['email'],'Quotation '+quote['number'],body,now(),'Quotation',1,'sent','sent',quote['digest'],user['id']))
    db.execute("UPDATE quotes SET status='sent',sent_at=? WHERE id=?", (now(), quote_id))
    db.execute("UPDATE rfqs SET status='sent' WHERE id=?", (rfq_id,))
    audit(db, user['tenant_id'], user['name'], 'quotation.send_simulated', rfq_id, {'quote_id': quote_id, 'recipient': rfq['customer_email'], 'holds': allocations})
    return {'message': 'Send simulated. The local outbox and stock holds were recorded; no email was delivered.', 'id': oid}

def candidate_products(db, tenant, description):
    import re
    from difflib import SequenceMatcher
    tokens = set(re.findall(r'[a-z0-9]+', description.lower()))
    candidates = []
    for p in rows(db, 'SELECT * FROM products WHERE tenant_id=?', (tenant,)):
        text = f"{p['name']} {p['sku']} {p['description']} {p['color']} {p['material']}".lower()
        words = set(re.findall(r'[a-z0-9]+', text))
        overlap = len(tokens & words) / max(1, len(tokens))
        score = min(98, int(35 + 58 * overlap + 8 * SequenceMatcher(None, description.lower(), p['name'].lower()).ratio()))
        differences = []
        for color in ('black', 'white', 'grey', 'cream', 'oak', 'walnut', 'blue'):
            if color in tokens and color not in text:
                differences.append(f'Requested {color}; catalogue finish is {p["color"]}.')
                score -= 18
        if p['sku'].lower() in description.lower():
            score = 99
        p.update(score=max(0, score), differences=differences, availability=available(db, p))
        candidates.append(p)
    return sorted(candidates, key=lambda p: p['score'], reverse=True)[:3]

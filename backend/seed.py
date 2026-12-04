from datetime import datetime, timedelta, timezone
from .auth import hash_password
from .db import audit, dump, now, row, transaction, uid
from .domain import draft_quote, submit_quote, approve_quote, rfq_lines, send_sample

SETTINGS = {'vat_bps': 500, 'approval_threshold': 10, 'validity_days': 30, 'automation': True, 'timezone': 'Asia/Dubai', 'currency': 'AED', 'company': 'Libero Furniture', 'signature': 'Libero Sales Team', 'payment_terms': '50% advance, balance before delivery.', 'warranty': '12-month manufacturer warranty.', 'address': 'Dubai, United Arab Emirates'}

def insert(db, table, data):
    db.execute(f'INSERT INTO {table}({",".join(data)}) VALUES({",".join("?" for _ in data)})', tuple(data.values()))

def seed():
    with transaction() as db:
        if row(db, 'SELECT id FROM tenants LIMIT 1'):
            return
        tenant = 'libero-sample'
        insert(db, 'tenants', {'id': tenant, 'name': 'Libero Furniture', 'sample': 1, 'settings': dump(SETTINGS)})
        users = [
            ('admin', 'Ananya Sharma', 'admin@shivai.local', 'administrator'),
            ('manager', 'Omar Hassan', 'manager@shivai.local', 'sales_manager'),
            ('sales', 'Sarah Mitchell', 'sales@shivai.local', 'sales_executive'),
            ('management', 'Daniel Roberts', 'management@shivai.local', 'management'),
            ('sales2', 'Zara Ahmed', 'zara@shivai.local', 'sales_executive'),
        ]
        password = hash_password('ShivAi@2026!')
        for user_id, name, email, role in users:
            insert(db, 'users', {'id': user_id, 'tenant_id': tenant, 'name': name, 'email': email, 'password': password, 'role': role})
        customers = [
            ('dubai-design', 'Dubai Design Studio', 'Amelia Watson', 'procurement@dubaidesign.example', 'Design & fit-out'),
            ('emirates', 'Emirates Business Centre', 'Khalid Mansoor', 'purchasing@emiratesbusiness.example', 'Corporate'),
            ('palm', 'Palm Hospitality Group', 'Sophie Laurent', 'projects@palmhospitality.example', 'Hospitality'),
            ('nord', 'Nord & Co. Interiors', 'Nora Jensen', 'studio@nordinteriors.example', 'Design & fit-out'),
            ('al-noor', 'Al Noor Properties', 'Hassan Ali', 'procurement@alnoor.example', 'Real estate'),
            ('bluewaters', 'Bluewaters Collective', 'James Chen', 'hello@bluewaters.example', 'Corporate'),
        ]
        for cid, name, contact, email, segment in customers:
            insert(db, 'customers', {'id': cid, 'tenant_id': tenant, 'name': name, 'email': email, 'contact': contact, 'address': 'Dubai, United Arab Emirates', 'segment': segment})
        parts = [('FRAME','Chair frame',25,1),('SEAT','Upholstered seat',24,1),('BACK','Mesh backrest',22,1),('ARM','Armrest',40,2),('BASE','Five-star base',30,1),('GAS','Gas lift',28,1),('CASTOR','Castor wheel',105,5),('FABRIC','Upholstery fabric',33,1.5),('FOAM','Seat foam',26,1),('FIX','Fixing kit',50,1)]
        for sku, name, stock, per in parts:
            insert(db, 'components', {'id': uid(), 'tenant_id': tenant, 'sku': sku, 'name': name, 'stock': stock, 'unit': 'm' if sku == 'FABRIC' else 'pcs'})
        bom = [{'sku': sku, 'per': per, 'scrap': 0} for sku, _, _, per in parts]
        products = [
            ('chair-mesh','CHR-101-BK','Executive Mesh Chair','Chairs','Ergonomic task chair, adjustable lumbar support, 650 × 650 × 1180 mm.','Mesh / aluminium','Black','Matt',68500,20,'chair',bom,5),
            ('chair-cream','CHR-204-CR','Luna Lounge Chair','Chairs','Sculpted lounge chair, soft boucle upholstery, 760 × 740 × 820 mm.','Boucle / oak','Cream','Natural',124000,32,'lounge',None,14),
            ('desk-oak','DSK-310-OAK','Forma Executive Desk','Desks','Oak veneer desk, cable management, 1600 × 800 × 750 mm.','Oak veneer','Oak','Natural',189000,48,'desk',None,14),
            ('table-meeting','TBL-420-WN','Arc Meeting Table','Tables','Walnut meeting table for eight people, 2400 × 1100 × 750 mm.','Walnut veneer','Walnut','Satin',345000,12,'table',None,21),
            ('sofa-grey','SOF-520-GR','Milo Three-Seater Sofa','Sofas','Commercial-grade fabric sofa, 2200 × 900 × 780 mm.','Fabric','Grey','Textured',268000,18,'sofa',None,21),
            ('chair-meeting','CHR-110-GR','Vista Meeting Chair','Chairs','Stackable upholstered meeting chair, 540 × 560 × 820 mm.','Fabric / steel','Grey','Powder coated',42500,85,'meeting',None,7),
            ('storage','STG-610-WH','Linea Storage Cabinet','Storage','Lockable office storage, 900 × 450 × 1200 mm.','Laminate','White','Matt',92000,24,'cabinet',None,10),
            ('table-round','TBL-210-OAK','Pebble Side Table','Tables','Solid oak side table, diameter 500 × 480 mm.','Solid oak','Oak','Natural',38000,40,'roundtable',None,7),
        ]
        for pid, sku, name, category, desc, material, color, finish, price, stock, kind, product_bom, lead in products:
            insert(db, 'products', {'id': pid, 'tenant_id': tenant, 'sku': sku, 'name': name, 'category': category, 'description': desc, 'material': material, 'color': color, 'finish': finish, 'price': price, 'stock': stock, 'kind': kind, 'bom': dump(product_bom) if product_bom else None, 'lead_days': lead, 'synced_at': now()})
        actor = {'id': 'admin', 'tenant_id': tenant, 'name': 'Ananya Sharma', 'role': 'administrator'}
        requests = [
            ('dubai-design', 'Office fit-out · Downtown Dubai', [('desk-oak', 12), ('chair-mesh', 24), ('storage', 6)], 'needs_review', 1),
            ('emirates', 'Executive workspace furniture', [('chair-mesh', 8), ('desk-oak', 4)], 'awaiting_approval', 2),
            ('palm', 'Palm Jumeirah · guest lounge', [('chair-cream', 8), ('sofa-grey', 4), ('table-round', 8)], 'needs_review', 3),
            ('nord', 'Meeting room collection', [('table-meeting', 2), ('chair-meeting', 16)], 'ready_to_send', 4),
            ('al-noor', 'New headquarters · Phase 2', [('desk-oak', 18), ('storage', 12)], 'new', 5),
            ('bluewaters', 'Co-working lounge refresh', [('chair-cream', 6), ('table-round', 6)], 'needs_review', 6),
            ('dubai-design', 'Boardroom chairs · initial order', [('chair-mesh', 8)], 'sent', 7),
            ('emirates', 'Visitor seating for reception', [('chair-meeting', 12)], 'sent', 8),
            ('palm', 'Hotel suite side tables', [('table-round', 10)], 'won', 10),
            ('nord', 'Studio workstation samples', [('desk-oak', 2)], 'lost', 11),
            ('al-noor', 'Reception furniture package', [('sofa-grey', 2), ('chair-cream', 4)], 'new', 0),
            ('bluewaters', 'Storage for the design team', [('storage', 8)], 'needs_review', 1),
        ]
        for index, (cid, subject, requested, state, days) in enumerate(requests):
            rid = f'rfq-{index + 1}'
            date = (datetime.now(timezone.utc) - timedelta(days=days, hours=index % 6)).isoformat()
            body_lines = []
            for pid, qty in requested:
                product = row(db, 'SELECT * FROM products WHERE id=?', (pid,))
                body_lines.append(f"{qty} x {product['name']} ({product['sku']}) — {product['color']}, {product['material']}.")
            body = 'Dear Libero team,\n\nPlease share your best quotation for the following:\n\n' + '\n'.join(body_lines) + '\n\nDelivery to Dubai. Please include availability, lead times and VAT.\n\nMany thanks,\n' + next(c[2] for c in customers if c[0] == cid)
            insert(db, 'rfqs', {'id': rid, 'tenant_id': tenant, 'number': f'RFQ-{datetime.now().strftime("%y%m")}-{1041 + index}', 'customer_id': cid, 'subject': subject, 'body': body, 'status': 'new', 'owner_id': 'sales' if index % 3 else 'sales2', 'received_at': date, 'delivery_date': (datetime.now(timezone.utc) + timedelta(days=21)).date().isoformat(), 'source': 'sample_email'})
            for position, (pid, qty) in enumerate(requested, 1):
                product = row(db, 'SELECT * FROM products WHERE id=?', (pid,))
                insert(db, 'lines', {'id': uid(), 'rfq_id': rid, 'position': position, 'description': product['name'] + ' — ' + product['color'], 'quantity': qty, 'specs': dump({'material': product['material'], 'finish': product['finish'], 'color': product['color'], 'dimensions': product['description'].split(', ')[-1]}), 'source': dump({'type': 'email', 'paragraph': position + 2, 'excerpt': body_lines[position - 1]}), 'product_id': pid if state != 'new' else None, 'score': 97 if index % 4 else 86, 'differences': dump(['Confirm the requested finish before approval.'] if index == 2 and position == 1 else []), 'review': 'approved' if state not in ('needs_review','new') else 'pending'})
            audit(db, tenant, 'Intake Agent', 'rfq.received', rid, {'customer': next(c[1] for c in customers if c[0] == cid), 'sample': True})
            if state != 'new':
                draft_quote(db, actor, rid)
                if state in ('awaiting_approval','ready_to_send','sent','won','lost'):
                    submit_quote(db, actor, rid)
                    quote = row(db, 'SELECT * FROM quotes WHERE rfq_id=? ORDER BY version DESC', (rid,))
                    if state != 'awaiting_approval':
                        approve_quote(db, actor, rid, quote['id'])
                    if state in ('sent','won','lost'):
                        db.execute('INSERT INTO pdf_reviews VALUES(?,?,?,?)', (quote['id'], 'admin', quote['digest'], now()))
                        send_sample(db, actor, rid, quote['id'])
                        if state in ('won','lost'):
                            db.execute('UPDATE quotes SET status=?,outcome=? WHERE id=?', (state, state, quote['id']))
                            db.execute('UPDATE rfqs SET status=? WHERE id=?', (state, rid))
                            db.execute('UPDATE holds SET status=? WHERE quote_id=?', ('confirmed' if state == 'won' else 'released', quote['id']))
            db.execute('UPDATE rfqs SET received_at=? WHERE id=?', (date, rid))

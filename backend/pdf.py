import io
from html import escape
from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle

def render_quote(rfq, quote, settings, sample=False):
    buffer = io.BytesIO()
    pdf = SimpleDocTemplate(buffer, pagesize=(210*mm,297*mm), rightMargin=20*mm, leftMargin=20*mm, topMargin=18*mm, bottomMargin=18*mm, title=quote['number'])
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name='SmallLabel', fontName='Helvetica', fontSize=9, textColor=colors.HexColor('#667085'), leading=14))
    styles.add(ParagraphStyle(name='Cell', fontName='Helvetica', fontSize=9, leading=14))
    styles.add(ParagraphStyle(name='RightSmall', parent=styles['Cell'], alignment=TA_RIGHT))
    money = lambda n: f'{n / 100:,.2f}'
    p = lambda text, style='Cell': Paragraph(escape(str(text)), styles[style])
    story = [p(settings.get('company','Libero Furniture'), 'Title'), p(settings.get('address','Dubai, United Arab Emirates'), 'SmallLabel'), Spacer(1,10*mm), p('QUOTATION','Heading1'), p(f"{quote['number']}  /  Version {quote['version']}", 'SmallLabel'), Spacer(1,6*mm)]
    if sample:
        story += [p('SAMPLE WORKSPACE · This document uses invented customer and catalogue data.', 'SmallLabel'), Spacer(1,4*mm)]
    story += [p(rfq['customer'],'Heading3'), p(rfq.get('contact','')), p(rfq['customer_email']), p(rfq.get('customer_address','')), Spacer(1,5*mm), p(rfq['subject'],'Heading3'), p(f"Date: {quote['created_at'][:10]}  |  Valid until: {quote['valid_until']}  |  Currency: AED",'SmallLabel'), Spacer(1,7*mm)]
    data = [[p('DESCRIPTION'),p('QTY'),p('UNIT PRICE'),p('AMOUNT')]]
    for line in quote['lines']:
        if line.get('omitted'):
            continue
        description = escape(line['product_name'] or line['description']) + '<br/><font color="#667085">' + escape(line.get('sku') or '') + '</font>'
        specs = ', '.join(f'{k}: {v}' for k,v in line.get('specs',{}).items() if v)
        if specs:
            description += '<br/>' + escape(specs)
        if line.get('discount'):
            description += f"<br/>Discount: {line['discount']/100:g}%"
        data.append([Paragraph(description,styles['Cell']),p(f"{line['quantity']:g} {line['unit']}"),p(money(line['price']),'RightSmall'),p(money(line['total']),'RightSmall')])
    table = Table(data, colWidths=[96*mm,18*mm,27*mm,29*mm], repeatRows=1)
    table.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,0),colors.HexColor('#f1f4fb')),('VALIGN',(0,0),(-1,-1),'TOP'),('TOPPADDING',(0,0),(-1,-1),10),('BOTTOMPADDING',(0,0),(-1,-1),10),('LINEBELOW',(0,0),(-1,-1),.5,colors.HexColor('#e6eaf1'))]))
    story += [table, Spacer(1,7*mm)]
    totals = quote['totals']
    summary = [('Subtotal',totals['subtotal']),('Discount',-totals['discount']),('Delivery',totals['delivery']),('Installation',totals['installation']),(f"VAT ({totals['vat_bps']/100:g}%)",totals['vat']),('Total AED',totals['total'])]
    table = Table([[p(k),p(money(v),'RightSmall')] for k,v in summary], colWidths=[135*mm,35*mm])
    table.setStyle(TableStyle([('BACKGROUND',(0,-1),(-1,-1),colors.HexColor('#eaf0ff')),('TOPPADDING',(0,0),(-1,-1),6),('BOTTOMPADDING',(0,0),(-1,-1),6)]))
    story += [table,Spacer(1,9*mm),p('Terms & conditions','Heading3')]
    for label,key in [('Payment','payment_terms'),('Warranty','warranty')]:
        story += [p(f'{label}: {settings.get(key, "To be confirmed")}', 'SmallLabel')]
    story += [p('Delivery and installation are subject to the approved line specifications and confirmed availability.','SmallLabel'),p(f"Approval status: {quote['status'].replace('_',' ').title()} · All values calculated by the pricing service.",'SmallLabel')]
    def footer(canvas, doc):
        canvas.setFont('Helvetica',8)
        canvas.setFillColor(colors.HexColor('#667085'))
        canvas.drawString(20*mm,12*mm,'Prepared with ShivAi Sales Automation')
        canvas.drawRightString(190*mm,12*mm,f'Page {doc.page}')
    pdf.build(story,onFirstPage=footer,onLaterPages=footer)
    return buffer.getvalue()

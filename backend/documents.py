import csv
import io
import re
from pathlib import Path

def extract_pages(path: Path):
    suffix = path.suffix.lower()
    if suffix == '.pdf':
        from pypdf import PdfReader
        reader = PdfReader(path)
        if len(reader.pages) > 150:
            raise ValueError('Use a document with 150 pages or fewer.')
        return [{'page': i + 1, 'text': (page.extract_text() or '')[:30000]} for i, page in enumerate(reader.pages)]
    if suffix == '.docx':
        from docx import Document
        document = Document(path)
        paragraphs = [{'paragraph': i + 1, 'text': p.text} for i, p in enumerate(document.paragraphs) if p.text.strip()]
        for n, table in enumerate(document.tables):
            for i, row in enumerate(table.rows):
                paragraphs.append({'table': n + 1, 'row': i + 1, 'text': ' | '.join(c.text for c in row.cells)})
        return paragraphs[:2000]
    if suffix == '.xlsx':
        from openpyxl import load_workbook
        book = load_workbook(path, data_only=True, read_only=True)
        pages = []
        for sheet in book:
            for i, values in enumerate(sheet.iter_rows(max_row=2000, max_col=40, values_only=True), 1):
                cells = [str(v) if v is not None else '' for v in values]
                if any(cells):
                    pages.append({'sheet': sheet.title, 'row': i, 'text': ' | '.join(cells)})
        book.close()
        return pages
    if suffix in ('.txt', '.csv', '.eml'):
        return [{'paragraph': i + 1, 'text': line} for i, line in enumerate(path.read_text(encoding='utf-8-sig', errors='replace').splitlines()) if line.strip()][:2000]
    if suffix in ('.png', '.jpg', '.jpeg', '.webp', '.heic'):
        return [{'text': '', 'requires_vision': True, 'note': 'Image saved. Assign it to a line; a configured vision provider is needed for automated image interpretation.'}]
    raise ValueError('Supported files: PDF, DOCX, XLSX, CSV, TXT, EML, JPG, PNG, WEBP and HEIC.')

def extract_requirements(text, source=None):
    result = []
    for n, line in enumerate(text.splitlines(), 1):
        clean = line.strip(' \t•*-')
        patterns = [r'^(\d+(?:\.\d+)?)\s*(?:x|×|pcs?\b|pieces?\b|units?\b|nos?\b)\s*[:.\-]?\s*(.+)$', r'^(.+?)\s*[:\-|]\s*(\d+(?:\.\d+)?)\s*(?:pcs?|units?|nos?)?\s*$']
        match = re.match(patterns[0], clean, re.I)
        if match:
            quantity, description = float(match[1]), match[2]
        else:
            match = re.match(patterns[1], clean, re.I)
            if not match:
                continue
            description, quantity = match[1], float(match[2])
        if len(description) < 3 or len(description) > 1500 or quantity > 100000:
            continue
        result.append({'description': description, 'quantity': quantity, 'source': {**(source or {'type': 'email'}), 'paragraph': n, 'excerpt': clean}, 'specs': {}})
    return result[:200]

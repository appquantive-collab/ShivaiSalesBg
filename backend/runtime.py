"""Local demo heartbeat, including when no browser tab is open."""
import asyncio
import logging
from .db import rows, transaction
from .followups import prepare_replies, deliver_due_replies
from .operations import snapshot
from .automation import process_job
from .line_discussions import process_pending

def tick():
    jobs=[]
    with transaction() as db:
        for tenant in rows(db,'SELECT * FROM tenants WHERE sample=1'):
            prepare_replies(db,tenant)
            deliver_due_replies(db,tenant)
            process_pending(db,tenant)
            admin=next(iter(rows(db,"SELECT id,tenant_id,name,email,role FROM users WHERE tenant_id=? AND role='administrator' AND active=1 LIMIT 1",(tenant['id'],))),None)
            if admin:
                _,queued=snapshot(db,admin);jobs.extend(queued)
    for job in jobs:process_job(job)

async def heartbeat(stop):
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(),timeout=5)
        except asyncio.TimeoutError:
            try:await asyncio.to_thread(tick)
            except Exception:logging.getLogger('shivai.demo').exception('Demo heartbeat failed; it will retry.')

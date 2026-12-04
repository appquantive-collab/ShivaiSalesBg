import hashlib
import hmac
import secrets
import time

from fastapi import HTTPException, Request
from .db import audit, row, transaction, uid

ROLES = ('administrator', 'management', 'sales_manager', 'sales_executive')
EDITORS = ('administrator', 'sales_manager', 'sales_executive')
MANAGERS = ('administrator', 'sales_manager')

def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    value = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), n=16384, r=8, p=1).hex()
    return f'{salt}${value}'

def verify_password(password, encoded):
    try:
        salt, value = encoded.split('$')
        return hmac.compare_digest(hash_password(password, salt).split('$')[1], value)
    except (ValueError, TypeError):
        return False

def public_user(user):
    return {k: user[k] for k in ('id', 'tenant_id', 'name', 'email', 'role')}

def current_user(request: Request):
    cookie = request.cookies.get('shivai_session', '')
    if not cookie:
        raise HTTPException(401, 'Sign in to continue.')
    with transaction() as db:
        user = row(db, 'SELECT u.* FROM users u JOIN sessions s ON s.user_id=u.id WHERE s.hash=? AND s.expires>? AND u.active=1',
            (hashlib.sha256(cookie.encode()).hexdigest(), time.time()))
    if not user:
        raise HTTPException(401, 'Your session has expired. Please sign in again.')
    return public_user(user)

def require(user, roles):
    if user['role'] not in roles:
        raise HTTPException(403, 'Your role does not allow this action.')

def create_session(db, user, response):
    token = secrets.token_urlsafe(40)
    db.execute('INSERT INTO sessions VALUES(?,?,?)', (hashlib.sha256(token.encode()).hexdigest(), user['id'], time.time() + 86400))
    response.set_cookie('shivai_session', token, max_age=86400, httponly=True, samesite='strict', secure=False, path='/')
    audit(db, user['tenant_id'], user['name'], 'auth.signed_in')

def rate_limit(db, key):
    stamp = time.time()
    limit = row(db, 'SELECT * FROM attempts WHERE key=?', (key,))
    if limit and limit['reset'] > stamp and limit['count'] >= 12:
        raise HTTPException(429, 'Too many sign-in attempts. Try again in 15 minutes.')
    if not limit or limit['reset'] <= stamp:
        db.execute('INSERT OR REPLACE INTO attempts VALUES(?,?,?)', (key, 1, stamp + 900))
    else:
        db.execute('UPDATE attempts SET count=count+1 WHERE key=?', (key,))

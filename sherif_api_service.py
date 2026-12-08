"""Minimal SHERIF metadata API host for per-company HTTPS deployment.

Set SHERIF_DATABASE_URL, SHERIF_TENANT_ID and SHERIF_API_SIGNING_KEY in the
server environment. No secrets or network connections are created on import.
"""
from __future__ import annotations
import base64,hashlib,hmac,json,os,time,uuid,threading,re
from urllib.parse import urlsplit,parse_qsl
from fastapi import FastAPI,HTTPException,Request
from sherif_admin_api import install_admin_routes
from sherif_sync_api import install_sync_routes

app=FastAPI(title='SHERIF tenant metadata API',docs_url=None,redoc_url=None)
_LOGIN_LOCK=threading.Lock();_LOGIN_ATTEMPTS={}

class _ConnectionAdapter:
    """Expose DB-API execute() while retaining psycopg2 cursor transactions."""
    def __init__(self, connection):
        self._connection=connection;self._cursors=[]
    def execute(self, sql, params=None):
        from psycopg2.extras import DictCursor
        cursor=self._connection.cursor(cursor_factory=DictCursor);self._cursors.append(cursor)
        cursor.execute(sql.replace('?', '%s'), params or ())
        return cursor
    def cursor(self, *args, **kwargs):return self._connection.cursor(*args, **kwargs)
    def __enter__(self):self._connection.__enter__();return self
    def __exit__(self,*args):return self._connection.__exit__(*args)
    def __getattr__(self,name):return getattr(self._connection,name)
    def close(self):
        for cursor in self._cursors:
            try:cursor.close()
            except Exception:pass
        self._cursors.clear();self._connection.close()


def _tenant_id():
    try:return str(uuid.UUID(os.environ['SHERIF_TENANT_ID']))
    except Exception:raise HTTPException(503,'Tenant configuration unavailable') from None


def _ensure_identity_schema(conn):
    from sherif_cloud_identity import install_schema
    install_schema(conn)


def _database_url():
    value=os.environ.get('SHERIF_DATABASE_URL','').strip()
    try:
        p=urlsplit(value);q=dict(parse_qsl(p.query,keep_blank_values=True))
    except ValueError:raise HTTPException(503,'Database configuration invalid') from None
    if p.scheme not in ('postgres','postgresql') or not p.hostname or not p.username or not p.password or not p.path.strip('/') or q.get('sslmode')!='verify-full':
        raise HTTPException(503,'Database configuration unavailable')
    return value

def _connection():
    import psycopg2
    return _ConnectionAdapter(psycopg2.connect(_database_url(),sslmode='verify-full',connect_timeout=10))

def _signing_key():
    key=os.environ.get('SHERIF_API_SIGNING_KEY','').encode('utf-8')
    if len(key)<32:raise HTTPException(503,'Authentication is not configured')
    return key

def _b64(data):return base64.urlsafe_b64encode(data).decode().rstrip('=')
def _unb64(value):return base64.urlsafe_b64decode(value+'='*(-len(value)%4))
def _issue_token(actor):
    payload={'uid':str(actor['id']),'role':actor['role'],'tenant_id':str(actor['organization_id']),'branch_id':str(actor['branch_id']),'exp':int(time.time())+900}
    body=_b64(json.dumps(payload,separators=(',',':'),sort_keys=True).encode())
    return body+'.'+_b64(hmac.new(_signing_key(),body.encode(),hashlib.sha256).digest())
def _lookup_actor(conn,uid):
    try:
        row=conn.execute('SELECT id,username,password,role,branch_id,is_active FROM users WHERE id=%s',(uid,)).fetchone()
        if row and row[5]:return {'id':str(row[0]),'username':row[1],'role':row[3],'branch_id':str(row[4] or '')}
    except Exception:
        conn.rollback()
    try:
        row=conn.execute('SELECT id,username,role,branch_id FROM sherif_users WHERE id=%s AND active',(uid,)).fetchone()
        if row:
            from sherif_cloud_identity import lookup_numeric_identity
            mapped=lookup_numeric_identity(conn,os.environ['SHERIF_TENANT_ID'],row[0],row[3])
            if not mapped:return {'id':str(row[0]),'username':row[1],'role':row[2],'branch_id':str(row[3]),'identity_mapping_missing':True}
            user=conn.execute('SELECT id,branch_id,is_active FROM users WHERE id=%s',(mapped['id'],)).fetchone()
            branch=conn.execute('SELECT id,is_active FROM branches WHERE id=%s',(mapped['branch_id'],)).fetchone()
            if not user or not branch or not user[2] or not branch[1] or int(user[1] or 0)!=mapped['branch_id']:
                return None
            return {'id':str(mapped['id']),'username':row[1],'role':row[2],
                    'branch_id':str(mapped['branch_id']),'identity_id':str(row[0]),
                    'branch_identity_id':str(row[3])}
    except Exception:
        conn.rollback()
    return None

def _verify_password(password,stored):
    from control_services import _control_verify_password
    return _control_verify_password(password,stored)

def _actor(request:Request):
    raw=request.headers.get('authorization','')
    if not raw.startswith('Bearer '):raise HTTPException(401,'Authentication required')
    try:
        body,sig=raw[7:].split('.',1);expected=_b64(hmac.new(_signing_key(),body.encode(),hashlib.sha256).digest())
        if not hmac.compare_digest(sig,expected):raise ValueError
        payload=json.loads(_unb64(body))
        if int(payload['exp'])<int(time.time()):raise ValueError
        configured=str(uuid.UUID(os.environ['SHERIF_TENANT_ID']))
        if str(uuid.UUID(payload['tenant_id']))!=configured:raise ValueError
        conn=_connection()
        try:current=_lookup_actor(conn,payload['uid'])
        finally:conn.close()
        if current and current.get('identity_mapping_missing'):
            raise HTTPException(409,'Explicit numeric identity mapping required')
        if not current:raise ValueError
        return {'id':current['id'],'role':current['role'],'tenant_id':configured,'branch_id':current['branch_id'],
                'identity_id':current.get('identity_id',current['id']),
                'branch_identity_id':current.get('branch_identity_id',current['branch_id'])}
    except HTTPException:raise
    except Exception:raise HTTPException(401,'Session expired') from None

@app.post('/auth/login')
async def login(request:Request):
    global _LOGIN_ATTEMPTS
    try:body=await request.json();tenant=_tenant_id()
    except Exception:raise HTTPException(400,'Invalid login request') from None
    if not isinstance(body,dict):raise HTTPException(400,'Invalid login request')
    username=str(body.get('username') or '').strip();password=body.get('password')
    if not username or not isinstance(password,str) or len(username)>100 or len(password)>256:raise HTTPException(401,'Invalid credentials')
    now=time.monotonic();address=request.client.host if request.client else 'unknown';key=(address,username.casefold())
    with _LOGIN_LOCK:
        attempts=[stamp for stamp in _LOGIN_ATTEMPTS.get(key,[]) if now-stamp<300]
        if len(attempts)>=8:raise HTTPException(429,'Try again later')
        if key not in _LOGIN_ATTEMPTS and len(_LOGIN_ATTEMPTS)>=10000:
            _LOGIN_ATTEMPTS={k:[t for t in v if now-t<300] for k,v in _LOGIN_ATTEMPTS.items() if any(now-t<300 for t in v)}
        attempts.append(now);_LOGIN_ATTEMPTS[key]=attempts
    conn=_connection()
    client_identity=None
    try:
        _ensure_identity_schema(conn)
        try:
            row=conn.execute('SELECT id,username,password,role,branch_id,is_active FROM users WHERE username=%s',(username,)).fetchone()
            actor={'id':str(row[0]),'username':row[1],'role':row[3],'branch_id':str(row[4] or ''),'organization_id':tenant} if row and row[5] and _verify_password(password,row[2]) else None
        except Exception:
            conn.rollback();actor=None
        if actor is None:
            from sherif_cloud_identity import authenticate
            actor=authenticate(conn,tenant,username,password)
        if actor is not None:
            from sherif_cloud_identity import client_numeric_identity
            try:client_identity=client_numeric_identity(conn,tenant,actor)
            except ValueError:raise HTTPException(409,'Explicit numeric identity mapping required') from None
    except HTTPException:raise
    except Exception:actor=None
    finally:conn.close()
    if not actor:raise HTTPException(401,'Invalid credentials')
    with _LOGIN_LOCK:_LOGIN_ATTEMPTS.pop(key,None)
    user={'id':client_identity['id'],'username':actor['username'],'role':actor['role'],
          'branch_id':client_identity['branch_id'],'identity_id':client_identity['identity_id'],
          'branch_identity_id':client_identity['branch_identity_id']}
    return {'access_token':_issue_token(actor),'token_type':'bearer','expires_in':900,'user':user}


@app.get('/setup/status')
def setup_status():
    """Return only whether first-run setup is complete for this tenant."""
    conn=_connection()
    try:
        _ensure_identity_schema(conn)
        row=conn.execute('SELECT 1 FROM sherif_organizations WHERE id=%s',( _tenant_id(), )).fetchone()
        return {'configured':bool(row)}
    finally:conn.close()


@app.post('/setup/first-run')
async def first_run_setup(request:Request):
    """One-time tenant provisioning; requires an operator-provided secret."""
    configured=os.environ.get('SHERIF_INITIAL_SETUP_TOKEN','').encode('utf-8')
    supplied=request.headers.get('x-sherif-setup-token','').encode('utf-8')
    if len(configured)<32 or not hmac.compare_digest(configured,supplied):
        raise HTTPException(403,'Setup authorization required')
    try:
        body=await request.json();tenant=_tenant_id()
        company=str(body.get('company') or '').strip();activity=str(body.get('business_type') or '').strip()
        branch=str(body.get('branch') or '').strip();username=str(body.get('username') or '').strip();pin=body.get('pin')
        if not company or len(company)>120 or len(activity)>120 or not branch or len(branch)>120 or not username or len(username)>100 or not isinstance(pin,str) or not re.fullmatch(r'[0-9]{4}',pin,flags=re.ASCII):
            raise HTTPException(400,'Invalid first-run setup data')
    except HTTPException:raise
    except Exception:raise HTTPException(400,'Invalid first-run setup data') from None
    from sherif_local_identity import password_hash
    conn=_connection()
    try:
        _ensure_identity_schema(conn)
        with conn:
            conn.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('sherif-first-run:'+tenant,))
            exists=conn.execute('SELECT 1 FROM sherif_organizations WHERE id=%s',(tenant,)).fetchone()
            if exists:raise HTTPException(409,'SHERIF is already configured')
            branch_id,user_id=str(uuid.uuid4()),str(uuid.uuid4())
            conn.execute('INSERT INTO sherif_organizations(id,name,business_type) VALUES(%s,%s,%s)',(tenant,company,activity))
            conn.execute('INSERT INTO sherif_branches(id,organization_id,name) VALUES(%s,%s,%s)',(branch_id,tenant,branch))
            hashed=password_hash(pin)
            conn.execute('INSERT INTO sherif_users(id,organization_id,branch_id,username,password_hash,role) VALUES(%s,%s,%s,%s,%s,%s)',(user_id,tenant,branch_id,username,hashed,'Super_Admin'))
            from sherif_cloud_identity import provision_numeric_identity,ExistingNumericBusinessData
            try:numeric=provision_numeric_identity(conn,tenant,branch_id,user_id,username,branch,hashed)
            except ExistingNumericBusinessData:raise HTTPException(409,'Existing business IDs require an explicit verified mapping') from None
        return {'configured':True,'organization_id':tenant,'branch_id':branch_id,'user_id':user_id,
                'numeric_branch_id':numeric['branch_id'],'numeric_user_id':numeric['user_id']}
    except HTTPException:raise
    except Exception:raise HTTPException(503,'First-run setup unavailable') from None
    finally:conn.close()


@app.post('/setup/link-identity')
async def link_existing_identity(request:Request):
    """Explicitly bridge an existing Cloud identity to its verified numeric rows."""
    configured=os.environ.get('SHERIF_INITIAL_SETUP_TOKEN','').encode('utf-8')
    supplied=request.headers.get('x-sherif-setup-token','').encode('utf-8')
    if len(configured)<32 or not hmac.compare_digest(configured,supplied):
        raise HTTPException(403,'Setup authorization required')
    try:
        body=await request.json()
        branch_uuid=str(uuid.UUID(str(body.get('branch_identity_id') or '')))
        user_uuid=str(uuid.UUID(str(body.get('user_identity_id') or '')))
        branch_id=body.get('numeric_branch_id');user_id=body.get('numeric_user_id')
        if type(branch_id) is not int or type(user_id) is not int:
            raise ValueError
    except Exception:
        raise HTTPException(400,'Invalid identity mapping') from None
    tenant=_tenant_id();conn=_connection()
    try:
        _ensure_identity_schema(conn)
        with conn:
            conn.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',('sherif-identity-bridge:'+tenant,))
            exists=conn.execute('SELECT 1 FROM sherif_organizations WHERE id=%s',(tenant,)).fetchone()
            if not exists:raise HTTPException(409,'SHERIF is not configured')
            from sherif_cloud_identity import link_existing_numeric_identity
            try:
                result=link_existing_numeric_identity(conn,tenant,branch_uuid,user_uuid,branch_id,user_id)
            except ValueError:
                raise HTTPException(409,'Identity records do not match or are already linked') from None
        return {'linked':True,'numeric_branch_id':result['branch_id'],'numeric_user_id':result['user_id']}
    except HTTPException:raise
    except Exception:raise HTTPException(503,'Identity mapping unavailable') from None
    finally:conn.close()

install_admin_routes(app,_connection,_actor)
install_sync_routes(app,_connection,_actor,_tenant_id)

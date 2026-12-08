"""Mountable SHERIF admin endpoints for tenant labels and signed license revocations.

The host supplies its existing connection factory and authentication resolver.
No database connection, network listener, tenant, or secret is created on import.
"""
import json, re, uuid, threading
from datetime import datetime, timezone

LABEL_KEY_RE=re.compile(r'^[a-z][a-z0-9_.:-]{0,119}$')

def install_admin_routes(app, connection_factory, actor_resolver):
    """Install routes on the future per-customer HTTPS API app.

    actor_resolver(request) must validate the host's existing session/device token
    and return {id, role, tenant_id}. A separate auth system is intentionally not
    introduced here.
    """
    from fastapi import Depends, HTTPException, Request
    from sherif_licensing import verify_revocation_bundle,verify_owner_operator_token
    schema_lock=threading.Lock();schema_state={'ready':False}

    def actor_dep(request: Request):
        actor=actor_resolver(request)
        if not isinstance(actor,dict) or not actor.get('id') or not actor.get('role') or not actor.get('tenant_id'):
            raise HTTPException(401,'Authentication required')
        return actor

    def db_dep():
        conn=connection_factory()
        try: yield conn
        finally: conn.close()

    def ensure_schema(conn):
        if schema_state['ready']:return
        with schema_lock:
            if schema_state['ready']:return
            conn.execute('''CREATE TABLE IF NOT EXISTS sherif_program_label_state(
                tenant_id UUID PRIMARY KEY, revision BIGINT NOT NULL DEFAULT 0)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS sherif_program_labels(
                tenant_id UUID NOT NULL, label_key TEXT NOT NULL, label_value TEXT NOT NULL,
                revision BIGINT NOT NULL, changed_by TEXT NOT NULL, changed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                PRIMARY KEY(tenant_id,label_key))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS sherif_program_label_events(
                event_id UUID PRIMARY KEY, tenant_id UUID NOT NULL, revision BIGINT NOT NULL,
                actor_id TEXT NOT NULL, accepted_at TIMESTAMPTZ NOT NULL DEFAULT now())''')
            conn.execute('''CREATE TABLE IF NOT EXISTS sherif_license_revocations(
                tenant_id UUID PRIMARY KEY, envelope JSONB NOT NULL, updated_at TIMESTAMPTZ NOT NULL DEFAULT now())''')
            conn.commit();schema_state['ready']=True

    @app.get('/sync/program-labels')
    def read_program_labels(actor=Depends(actor_dep), conn=Depends(db_dep)):
        try: tenant=str(uuid.UUID(str(actor['tenant_id'])))
        except ValueError: raise HTTPException(403,'Tenant identity unavailable') from None
        ensure_schema(conn)
        state=conn.execute('SELECT revision FROM sherif_program_label_state WHERE tenant_id=%s',(tenant,)).fetchone()
        rows=conn.execute('SELECT label_key,label_value FROM sherif_program_labels WHERE tenant_id=%s ORDER BY label_key',(tenant,)).fetchall()
        return {'tenant_id':tenant,'revision':int(state[0]) if state else 0,'labels':{r[0]:r[1] for r in rows}}

    @app.post('/admin/program-labels')
    def write_program_labels(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        if actor['role'] not in ('Super_Admin','Admin'): raise HTTPException(403,'Administrator required')
        try: tenant=str(uuid.UUID(str(actor['tenant_id'])));event=str(uuid.UUID(str(body.get('event_id'))))
        except (ValueError,TypeError): raise HTTPException(400,'Invalid tenant or event') from None
        expected=body.get('expected_revision');labels=body.get('labels')
        if type(expected) is not int or expected<0 or not isinstance(labels,dict) or len(labels)>500: raise HTTPException(400,'Invalid label update')
        clean={}
        for key,value in labels.items():
            if not isinstance(key,str) or not LABEL_KEY_RE.fullmatch(key) or not isinstance(value,str) or not 1<=len(value.strip())<=100:
                raise HTTPException(400,'Invalid label')
            clean[key]=value.strip()
        try:
            ensure_schema(conn)
            conn.execute('BEGIN')
            prior=conn.execute('SELECT revision FROM sherif_program_label_events WHERE event_id=%s',(event,)).fetchone()
            if prior:
                conn.rollback();return {'tenant_id':tenant,'revision':int(prior[0]),'duplicate':True}
            row=conn.execute('SELECT revision FROM sherif_program_label_state WHERE tenant_id=%s FOR UPDATE',(tenant,)).fetchone()
            current=int(row[0]) if row else 0
            if current!=expected: conn.rollback();raise HTTPException(409,'Revision conflict')
            revision=current+1
            conn.execute('INSERT INTO sherif_program_label_state(tenant_id,revision) VALUES(%s,%s) ON CONFLICT(tenant_id) DO UPDATE SET revision=EXCLUDED.revision',(tenant,revision))
            for key,value in clean.items():
                conn.execute('INSERT INTO sherif_program_labels(tenant_id,label_key,label_value,revision,changed_by) VALUES(%s,%s,%s,%s,%s) ON CONFLICT(tenant_id,label_key) DO UPDATE SET label_value=EXCLUDED.label_value,revision=EXCLUDED.revision,changed_by=EXCLUDED.changed_by,changed_at=now()',(tenant,key,value,revision,str(actor['id'])))
            conn.execute('INSERT INTO sherif_program_label_events(event_id,tenant_id,revision,actor_id) VALUES(%s,%s,%s,%s)',(event,tenant,revision,str(actor['id'])))
            conn.commit()
            return {'tenant_id':tenant,'revision':revision,'duplicate':False}
        except HTTPException: raise
        except Exception:
            conn.rollback();raise HTTPException(503,'Label update unavailable') from None

    @app.post('/admin/devices/rename')
    def rename_device(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        if actor['role'] not in ('Super_Admin','Manager'): raise HTTPException(403,'Device administrator required')
        try:
            device=str(uuid.UUID(str(body.get('device_id'))));branch=int(body.get('branch_id'))
            name=str(body.get('device_name') or '').strip()
            if not 1<=branch<=2**31-1 or not 1<=len(name)<=80: raise ValueError
        except (ValueError,TypeError): raise HTTPException(400,'Invalid device rename') from None
        try:
            conn.execute('ALTER TABLE branch_devices ADD COLUMN IF NOT EXISTS device_name TEXT')
            row=conn.execute('UPDATE branch_devices SET device_name=%s,updated_at=CURRENT_TIMESTAMP WHERE device_id=%s AND branch_id=%s AND is_active=TRUE RETURNING device_id',(name,device,branch)).fetchone()
            if not row: raise HTTPException(404,'Active device not found')
            conn.commit()
            return {'device_id':device,'branch_id':branch,'device_name':name,'updated':True}
        except HTTPException: raise
        except Exception:
            conn.rollback();raise HTTPException(503,'Device name update unavailable') from None

    @app.get('/admin/devices/branches')
    def registered_device_branches(actor=Depends(actor_dep), conn=Depends(db_dep)):
        if actor['role']!='Super_Admin':
            raise HTTPException(403,'Super Admin required')
        try:
            rows=conn.execute('SELECT id,branch_name,branch_type,location FROM branches WHERE is_active=TRUE ORDER BY id').fetchall()
            conn.commit()
            return {'branches':[{'id':int(r[0]),'branch_name':r[1],'branch_type':r[2] or '',
                                 'location':r[3] or ''} for r in rows]}
        except Exception:
            conn.rollback();raise HTTPException(503,'Branch list unavailable') from None

    @app.post('/admin/devices')
    def issue_registered_device(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Issue a device credential only while a Super Admin completes a reserved registration."""
        from sherif_device_auth import issue_device_token
        if actor['role']!='Super_Admin':
            raise HTTPException(403,'Super Admin required to complete device registration')
        try:
            device=str(uuid.UUID(str(body.get('device_id'))))
            branch=int(body.get('branch_id'))
            number=str(body.get('device_number') or '').strip()
            if not number.isascii() or not number.isdecimal() or not 1<=int(number)<=999999999:raise ValueError
            number=str(int(number))
            active=body.get('is_active',True)
            if active is not True or not (body.get('resume_existing') is True or body.get('reconfigure') is True):raise ValueError
            name=str(body.get('device_name') or '').strip()
            if name and len(name)>80:raise ValueError
        except (ValueError,TypeError,AttributeError):
            raise HTTPException(400,'Invalid device registration completion') from None
        try:
            conn.execute('ALTER TABLE branch_devices ADD COLUMN IF NOT EXISTS token_hash TEXT')
            conn.execute('ALTER TABLE branch_devices ADD COLUMN IF NOT EXISTS device_name TEXT')
            branch_row=conn.execute('SELECT id FROM branches WHERE id=%s AND is_active=TRUE',(branch,)).fetchone()
            if not branch_row:raise HTTPException(409,'Target branch is unavailable')
            registered=conn.execute('''SELECT branch_id,device_number,is_active FROM branch_devices
                WHERE device_id=%s FOR UPDATE''',(device,)).fetchone()
            if not registered:raise HTTPException(404,'Reserve the device in the registry first')
            if not bool(registered[2]):raise HTTPException(409,'Inactive registrations require explicit administrative release')
            if int(registered[0])!=branch or str(int(registered[1]))!=number:
                raise HTTPException(409,'Device identity or branch differs from the reserved registration')
            token,digest=issue_device_token()
            if name:
                updated=conn.execute('''UPDATE branch_devices SET token_hash=%s,device_name=%s,
                    updated_at=CURRENT_TIMESTAMP WHERE device_id=%s AND branch_id=%s AND is_active=TRUE
                    RETURNING device_id''',(digest,name,device,branch)).fetchone()
            else:
                updated=conn.execute('''UPDATE branch_devices SET token_hash=%s,updated_at=CURRENT_TIMESTAMP
                    WHERE device_id=%s AND branch_id=%s AND is_active=TRUE RETURNING device_id''',
                    (digest,device,branch)).fetchone()
            if not updated:raise HTTPException(409,'Device registration changed')
            conn.commit()
            return {'device_id':device,'branch_id':branch,'device_number':number,
                    'device_token':token,'active':True,'is_active':True,'registered':True}
        except HTTPException:
            conn.rollback();raise
        except Exception:
            conn.rollback();raise HTTPException(503,'Device registration unavailable') from None

    @app.get('/devices/registration-state')
    def device_registration_state(request: Request, conn=Depends(db_dep)):
        from sherif_device_auth import authenticate_device
        raw_id=request.headers.get('x-device-id','')
        try:
            device=authenticate_device(conn,request.headers)
        except ValueError:
            conn.rollback()
            try:device_id=str(uuid.UUID(raw_id))
            except (ValueError,TypeError,AttributeError):device_id=''
            raise HTTPException(403,{'code':'device_registration_invalid','device_id':device_id}) from None
        try:
            row=conn.execute('''SELECT device_number,is_active FROM branch_devices
                WHERE device_id=%s AND branch_id=%s''',(device['device_id'],device['branch_id'])).fetchone()
            if not row:
                conn.rollback()
                raise HTTPException(403,{'code':'device_registration_invalid','device_id':device['device_id']})
            conn.commit()
            return {'device_id':device['device_id'],'branch_id':device['branch_id'],
                    'device_number':str(row[0]),'is_active':bool(row[1])}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503,'Device registration state unavailable') from None

    @app.get('/license/revocations')
    def get_license_revocations(actor=Depends(actor_dep), conn=Depends(db_dep)):
        try: tenant=str(uuid.UUID(str(actor['tenant_id'])))
        except ValueError: raise HTTPException(403,'Tenant identity unavailable') from None
        ensure_schema(conn)
        row=conn.execute('SELECT envelope FROM sherif_license_revocations WHERE tenant_id=%s',(tenant,)).fetchone()
        return {'envelope':row[0] if row else None}

    @app.put('/admin/license/revocations')
    def put_license_revocations(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        if actor['role']!='Super_Admin': raise HTTPException(403,'Administrator required')
        try: tenant=str(uuid.UUID(str(actor['tenant_id'])))
        except ValueError: raise HTTPException(403,'Tenant identity unavailable') from None
        try:verify_owner_operator_token(body.get('operator_token'),tenant)
        except ValueError:raise HTTPException(403,'Owner authorization required') from None
        envelope=body.get('envelope')
        if not isinstance(envelope,dict): raise HTTPException(400,'Signed revocation envelope required')
        try: verify_revocation_bundle(envelope)
        except ValueError: raise HTTPException(400,'Invalid signed revocation envelope') from None
        ensure_schema(conn)
        previous=conn.execute('SELECT envelope FROM sherif_license_revocations WHERE tenant_id=%s',(tenant,)).fetchone()
        if previous:
            try:
                old_time=datetime.fromisoformat(str(previous[0]['payload']['generated_at']).replace('Z','+00:00'))
                new_time=datetime.fromisoformat(str(envelope['payload']['generated_at']).replace('Z','+00:00'))
            except (KeyError,TypeError,ValueError):raise HTTPException(409,'Existing revocation state is unreadable') from None
            if new_time<=old_time:raise HTTPException(409,'Revocation state must advance')
        conn.execute('INSERT INTO sherif_license_revocations(tenant_id,envelope) VALUES(%s,%s) ON CONFLICT(tenant_id) DO UPDATE SET envelope=EXCLUDED.envelope,updated_at=now()',(tenant,json.dumps(envelope)))
        conn.commit()
        return {'updated':True}

    return app

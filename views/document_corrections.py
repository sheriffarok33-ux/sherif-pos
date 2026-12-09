"""Online document-correction UI adapter over the shared correction service."""
import os
import uuid


def _tenant():
    try:
        value=os.environ.get('SHERIF_TENANT_ID')
        if not value:
            try:
                import streamlit as st
                value=st.secrets.get('SHERIF_TENANT_ID')
            except Exception:value=None
        return str(uuid.UUID(value))
    except (KeyError,ValueError,TypeError):
        raise RuntimeError('Company storage is not configured') from None


def _authorized(conn,user_id,branch_id):
    row=conn.execute('SELECT id,role,branch_id,allowed_branches,is_active FROM users WHERE id=?',(int(user_id),)).fetchone()
    if not row or not row['is_active'] or row['role'] not in ('Super_Admin','Admin','Manager'):
        raise PermissionError('Manager approval required')
    from views.branch_access import can_access_branch
    if not can_access_branch(dict(row),int(branch_id)):
        raise PermissionError('Branch access denied')
    actor=dict(row);actor['branch_id']=int(branch_id)
    return actor


def preview(conn,actor_id,kind,branch_id,number):
    from sherif_document_corrections import preview as shared_preview
    actor=_authorized(conn,actor_id,branch_id)
    return shared_preview(conn,_tenant(),actor_id,kind,int(branch_id),number)


def apply(conn,actor_id,body):
    from sherif_document_corrections import apply as shared_apply
    import sqlite3
    actor=_authorized(conn,actor_id,body.get('branch_id'))
    raw=getattr(conn,'_conn',conn)
    if isinstance(raw,sqlite3.Connection) and not raw.in_transaction:
        conn.execute('BEGIN IMMEDIATE')
    return shared_apply(conn,_tenant(),actor,body)


def has_corrections(conn,kind,source_id):
    from sherif_document_corrections import ensure_schema
    ensure_schema(conn)
    return bool(conn.execute("SELECT 1 FROM sherif_document_correction_requests WHERE tenant_id=? AND source_kind=? AND source_id=? AND status='applied' LIMIT 1",
                             (_tenant(),str(kind),int(source_id))).fetchone())


def list_history(conn,branch_id,limit=30):
    from sherif_document_corrections import ensure_schema
    ensure_schema(conn)
    return conn.execute("""SELECT request_uuid,source_kind AS kind,source_id,actor_id,result_json,created_at
        FROM sherif_document_correction_requests WHERE tenant_id=? AND branch_id=?
        ORDER BY created_at DESC,request_uuid DESC LIMIT ?""",(_tenant(),int(branch_id),max(1,min(int(limit),100)))).fetchall()


def transfer_correction_counts(conn,ids):
    values=sorted({int(source_id) for source_id in ids if int(source_id)>0})
    if not values:return {}
    from sherif_document_corrections import ensure_schema
    ensure_schema(conn)
    marks=','.join('?' for _ in values)
    rows=conn.execute("SELECT DISTINCT source_id FROM sherif_document_correction_requests WHERE tenant_id=? AND source_kind='transfer' AND status='applied' AND source_id IN ("+marks+")",
                      (_tenant(),*values)).fetchall()
    return {int(row[0]):1 for row in rows}

"""Transactional receiver for the existing local ERP outbox protocol.

The client sends structured row events, never executable SQL. Every reference
must be resolved through a device mapping or an exact natural-key identity.
"""
import hashlib
import json
import uuid
from decimal import Decimal

ERP_TABLES = frozenset({
    'item_barcodes','items','inventory_batches','suppliers','customers','purchases','purchase_items',
    'expenses','revenues','stock_adjustments','production_logs','transfer_logs',
    'transfer_safety_log','financial_vouchers','treasury_movements','supplier_payments',
    'employees','employee_financial_transactions','document_registry','damaged_stock',
})
ERP_FOREIGN_KEYS = {
    'branch_id':'branches','from_branch_id':'branches','to_branch_id':'branches',
    'main_branch_id':'branches','source_branch_id':'branches','item_id':'items',
    'source_item_id':'items','target_item_id':'items','supplier_id':'suppliers',
    'customer_id':'customers','purchase_id':'purchases','transfer_log_id':'transfer_logs',
    'employee_id':'employees','expense_id':'expenses','treasury_id':'treasuries','user_id':'users',
    'created_by':'users','granted_by':'users',
}
ERP_NATURAL_KEYS = {
    'item_barcodes':('namespace','barcode'),'items':('branch_id','item_code','item_name'),
    'suppliers':('supplier_name','phone'),'customers':('phone','customer_name'),
    'users':('username',),'branches':('branch_name',),'treasuries':('treasury_type','branch_id'),
    'purchases':('document_number',),'document_registry':('document_number',),
    'employees':('phone','full_name'),
}
LOCAL_ONLY_FIELDS = frozenset({'sync_status','sync_error','synced_at','remote_id','local_id'})
ERP_REFERENCE_TABLES = frozenset(ERP_FOREIGN_KEYS.values()) | frozenset({'branches','users','treasuries'})


class ERPConflict(ValueError):
    pass


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS sherif_sync_erp_receipts(
        tenant_id UUID NOT NULL,transaction_uuid UUID NOT NULL,payload_hash CHAR(64) NOT NULL,
        branch_id INTEGER NOT NULL,device_id UUID NOT NULL,sync_generation UUID NOT NULL,
        mappings_json TEXT NOT NULL,accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY(tenant_id,transaction_uuid))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS sherif_sync_erp_id_map(
        tenant_id UUID NOT NULL,device_id UUID NOT NULL,table_name TEXT NOT NULL,
        local_id BIGINT NOT NULL,remote_id BIGINT NOT NULL,
        PRIMARY KEY(tenant_id,device_id,table_name,local_id),
        UNIQUE(tenant_id,device_id,table_name,remote_id))""")
    conn.commit()


def payload_hash(body):
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'), default=str)
    if len(canonical.encode('utf-8')) > 2_000_000:
        raise ERPConflict('ERP payload too large')
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _positive(value):
    return type(value) is int and value > 0


def _columns(conn, table):
    if table not in ERP_TABLES:
        raise ERPConflict('ERP table is not allowed')
    rows = conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=%s",
                        (table,)).fetchall()
    columns = {str(row[0]) for row in rows}
    if 'id' not in columns:
        raise ERPConflict('ERP table schema is unavailable')
    return columns


def _mapping(conn, tenant, device, table, local_id):
    row = conn.execute("SELECT remote_id FROM sherif_sync_erp_id_map WHERE tenant_id=%s AND device_id=%s AND table_name=%s AND local_id=%s",
                       (tenant, device, table, local_id)).fetchone()
    return int(row[0]) if row else None


def _remember(conn, tenant, device, table, local_id, remote_id, mappings):
    if table not in ERP_TABLES or not _positive(local_id) or not _positive(remote_id):
        raise ERPConflict('Invalid ERP identity mapping')
    prior = conn.execute("SELECT remote_id FROM sherif_sync_erp_id_map WHERE tenant_id=%s AND device_id=%s AND table_name=%s AND local_id=%s FOR UPDATE",
                         (tenant, device, table, local_id)).fetchone()
    if prior and int(prior[0]) != remote_id:
        raise ERPConflict('Local ERP identity already maps to another server row')
    reverse = conn.execute("SELECT local_id FROM sherif_sync_erp_id_map WHERE tenant_id=%s AND device_id=%s AND table_name=%s AND remote_id=%s",
                           (tenant, device, table, remote_id)).fetchone()
    if reverse and int(reverse[0]) != local_id:
        raise ERPConflict('Server ERP row is already mapped to another local identity')
    if not prior:
        conn.execute("INSERT INTO sherif_sync_erp_id_map(tenant_id,device_id,table_name,local_id,remote_id) VALUES(%s,%s,%s,%s,%s)",
                     (tenant, device, table, local_id, remote_id))
    mappings[(table, local_id)] = remote_id


def _find_identity(conn, table, reference, branch_id, columns):
    identity = reference.get('identity') if isinstance(reference, dict) else None
    keys = ERP_NATURAL_KEYS.get(table)
    if not keys or not isinstance(identity, dict) or set(identity) != set(keys):
        return None
    if any(key not in columns or value is None or (isinstance(value, str) and not value.strip()) for key, value in identity.items()):
        return None
    where = ' AND '.join('"' + key + '"=%s' for key in keys)
    params = [identity[key] for key in keys]
    if 'branch_id' in columns:
        where += ' AND "branch_id"=%s'
        params.append(branch_id)
    rows = conn.execute('SELECT id FROM "' + table + '" WHERE ' + where + ' ORDER BY id LIMIT 2', tuple(params)).fetchall()
    if len(rows) > 1:
        raise ERPConflict('ERP natural identity is ambiguous')
    if not rows:
        return None
    remote = int(rows[0][0])
    supplied = reference.get('remote_id')
    if supplied is not None and (not _positive(supplied) or int(supplied) != remote):
        raise ERPConflict('ERP natural identity disagrees with the supplied remote reference')
    return remote


def _resolve_reference(conn, tenant, device, branch_id, table, local_value, reference, columns_cache, mappings):
    if not _positive(local_value) or table not in ERP_REFERENCE_TABLES:
        raise ERPConflict('Invalid ERP foreign-key reference')
    if not isinstance(reference, dict) or reference.get('table') != table or reference.get('local_id') != local_value:
        raise ERPConflict('ERP foreign-key proof is missing')
    if table in ERP_TABLES:
        remote = _mapping(conn, tenant, device, table, local_value)
    else:
        remote = None
    if remote is None:
        available = columns_cache.get(table)
        if available is None:
            rows = conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=%s",
                                (table,)).fetchall()
            available = {str(row[0]) for row in rows}
            columns_cache[table] = available
        remote = _find_identity(conn, table, reference, branch_id, available)
        if remote is None and table in ('branches','users') and reference.get('remote_id') == local_value:
            check = conn.execute('SELECT id,branch_id FROM "' + table + '" WHERE id=%s', (local_value,)).fetchone()
            if check and (table == 'branches' or int(check[1] or 0) == branch_id):
                remote = local_value
        if remote is None:
            raise ERPConflict('ERP reference has no proven server identity')
    supplied = reference.get('remote_id')
    if supplied is not None and (not _positive(supplied) or int(supplied) != remote):
        raise ERPConflict('ERP reference mapping conflict')
    exists = conn.execute('SELECT 1 FROM "' + table + '" WHERE id=%s', (remote,)).fetchone()
    if not exists:
        raise ERPConflict('ERP reference points to a missing server row')
    return remote


def _resolve_image(conn, tenant, device, branch_id, table, image, proof, columns_cache, mappings):
    if image is None:
        return None
    if not isinstance(image, dict) or not _positive(image.get('id')):
        raise ERPConflict('Invalid ERP row image')
    output = dict(image)
    # SQLite stores this consent flag as 0/1 while PostgreSQL stores BOOLEAN.
    if table == 'customers' and 'marketing_consent' in output:
        consent = output['marketing_consent']
        if type(consent) is int and consent in (0, 1):
            output['marketing_consent'] = bool(consent)
        elif consent is not None and type(consent) is not bool:
            raise ERPConflict('Invalid customer marketing consent value')
    refs = proof or {}
    for field, target in ERP_FOREIGN_KEYS.items():
        if field not in output or output[field] is None or output[field] == 0:
            continue
        # transfer_logs.created_by is a legacy username label (TEXT), not a users.id.
        if table == 'transfer_logs' and field == 'created_by' and isinstance(output[field], str):
            continue
        if not _positive(output[field]):
            raise ERPConflict('Invalid ERP foreign-key value')
        output[field] = _resolve_reference(conn, tenant, device, branch_id, target, output[field],
                                           refs.get(field), columns_cache, mappings)
    return output


def _assert_branch_scope(conn, table, image, branch_id, role):
    if image is None:
        return
    columns = _columns(conn, table)
    if table == 'treasury_movements' and image.get('branch_id') is None:
        voucher_no=str(image.get('voucher_no') or '').strip()
        vouchers=conn.execute('SELECT branch_id FROM financial_vouchers WHERE voucher_no=%s ORDER BY id LIMIT 2',(voucher_no,)).fetchall() if voucher_no else []
        if len(vouchers)!=1 or int(vouchers[0][0] or 0)!=branch_id:
            raise ERPConflict('ERP treasury movement has no matching branch voucher')
        return
    if 'branch_id' in columns:
        if int(image.get('branch_id') or 0) != branch_id:
            raise ERPConflict('ERP row is outside the authenticated branch')
        return
    if {'from_branch_id','to_branch_id'} <= columns:
        source, target = int(image.get('from_branch_id') or 0), int(image.get('to_branch_id') or 0)
        if branch_id not in (source, target):
            raise ERPConflict('ERP transfer is outside the authenticated branch')
        if int(conn.execute('SELECT COUNT(DISTINCT id) FROM branches WHERE id IN (%s,%s)', (source,target)).fetchone()[0]) != 2:
            raise ERPConflict('ERP transfer branch reference is invalid')
        return
    if {'main_branch_id','source_branch_id'} <= columns:
        main, source = int(image.get('main_branch_id') or 0), int(image.get('source_branch_id') or 0)
        if branch_id not in (main, source):
            raise ERPConflict('ERP damage record is outside the authenticated branch')
        if not conn.execute('SELECT 1 FROM branches WHERE id=%s',(main,)).fetchone() or not conn.execute('SELECT 1 FROM branches WHERE id=%s',(source,)).fetchone():
            raise ERPConflict('ERP damage branch reference is invalid')
        return
    if table == 'item_barcodes':
        code=str(image.get('item_code') or '').strip()
        if not code or not conn.execute('SELECT 1 FROM items WHERE branch_id=%s AND item_code=%s LIMIT 1',(branch_id,code)).fetchone():
            raise ERPConflict('ERP barcode is not owned by the authenticated branch')
        return
    parent = None
    parent_id = None
    for key, name in (('purchase_id','purchases'),('item_id','items'),('transfer_log_id','transfer_logs'),('employee_id','employees'),('treasury_id','treasuries')):
        if key in columns and image.get(key):
            parent, parent_id = name, image[key]
            break
    if parent:
        parent_columns=conn.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=%s",(parent,)).fetchall()
        scope_columns=[name for name in ('branch_id','from_branch_id','to_branch_id') if name in {str(r[0]) for r in parent_columns}]
        if not scope_columns:raise ERPConflict('ERP parent has no branch scope')
        row = conn.execute('SELECT '+','.join('"'+name+'"' for name in scope_columns)+' FROM "' + parent + '" WHERE id=%s', (parent_id,)).fetchone()
        if not row or branch_id not in [int(value) for value in row if value is not None]:
            raise ERPConflict('ERP parent record is outside the authenticated branch')
        return
    if table == 'customers':
        return
    if table == 'suppliers' and role in ('Super_Admin','Admin','Manager'):
        return
    raise ERPConflict('ERP row has no verifiable branch scope')


def _normalize(value):
    if isinstance(value, Decimal):
        return ('number', value.normalize())
    if isinstance(value, (int,float)) and not isinstance(value,bool):
        return ('number', Decimal(str(value)).normalize())
    if hasattr(value, 'isoformat'):
        return ('date',value.isoformat())
    if isinstance(value,str):
        from datetime import date,datetime
        if len(value)==10:
            try:return ('date',date.fromisoformat(value).isoformat())
            except ValueError:pass
        try:return ('date',datetime.fromisoformat(value.replace('Z','+00:00')).isoformat())
        except ValueError:
            try:return ('date',date.fromisoformat(value).isoformat())
            except ValueError:pass
    return value


def apply_transaction(conn, *, tenant_id, branch_id, device_id, actor_id, role, body):
    """Apply a complete local outbox transaction atomically and return its receipt."""
    try:
        txn = str(uuid.UUID(str(body.get('transaction_uuid'))))
        generation = str(uuid.UUID(str(body.get('sync_generation'))))
        payload_device = str(uuid.UUID(str(body.get('device_id'))))
    except (ValueError, TypeError, AttributeError):
        raise ERPConflict('Invalid ERP transaction identity') from None
    if payload_device != device_id:
        raise ERPConflict('ERP device identity mismatch')
    if body.get('protocol') != 1 or not isinstance(body.get('events'),list) or not 1 <= len(body['events']) <= 500:
        raise ERPConflict('Invalid ERP transaction structure')
    if role == 'Cashier' and any(event.get('table') != 'customers' for event in body['events'] if isinstance(event,dict)):
        raise PermissionError('ERP operation requires a manager role')
    if body.get('actor_id') is None:
        if role != 'Super_Admin':
            raise PermissionError('Legacy ERP operation requires Super Admin review')
        actor_id = int(actor_id)
    elif not _positive(body.get('actor_id')) or int(body['actor_id']) != int(actor_id):
        raise PermissionError('ERP actor differs from the authenticated session')
    digest = payload_hash(body)
    tenant = str(uuid.UUID(str(tenant_id)))
    conn.execute('SELECT pg_advisory_xact_lock(hashtext(%s))',(tenant+':erp:'+txn,))
    prior = conn.execute('''SELECT payload_hash,branch_id,device_id,sync_generation,mappings_json
        FROM sherif_sync_erp_receipts WHERE tenant_id=%s AND transaction_uuid=%s FOR UPDATE''',(tenant,txn)).fetchone()
    if prior:
        if prior[0].strip()!=digest or int(prior[1])!=branch_id or str(prior[2])!=device_id or str(prior[3])!=generation:
            raise ERPConflict('ERP transaction identity payload conflict')
        mappings=json.loads(prior[4])
        return {'transaction_uuid':txn,'payload_hash':digest,'mappings':mappings,'duplicate':True}
    generation_row=conn.execute('SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s FOR SHARE',(tenant,branch_id)).fetchone()
    if not generation_row or str(generation_row[0])!=generation:
        raise ERPConflict('Branch generation mismatch')
    if not conn.execute('SELECT id FROM branches WHERE id=%s AND is_active=TRUE',(branch_id,)).fetchone():
        raise ERPConflict('Branch is inactive')
    columns_cache={};mappings={};receipt_mappings=[];touched=[]
    for index,event in enumerate(body['events']):
        if not isinstance(event,dict) or event.get('table') not in ERP_TABLES:
            raise ERPConflict('ERP event table is not allowed')
        table=event['table'];local_id=event.get('local_id')
        if not _positive(local_id) or not isinstance(event.get('record'),dict):
            raise ERPConflict('Invalid ERP record identity')
        columns=columns_cache.setdefault(table,_columns(conn,table))
        record=event['record']
        if record.get('table')!=table or record.get('local_id')!=local_id:
            raise ERPConflict('ERP record reference mismatch')
        remote_id=mappings.get((table,local_id)) or _mapping(conn,tenant,device_id,table,local_id)
        if remote_id is None:
            remote_id=_find_identity(conn,table,record,branch_id,columns)
        if record.get('remote_id') is not None and (not _positive(record['remote_id']) or remote_id is not None and int(record['remote_id'])!=remote_id):
            raise ERPConflict('ERP record remote identity conflicts with its established mapping')
        before=_resolve_image(conn,tenant,device_id,branch_id,table,event.get('before'),event.get('before_references'),columns_cache,mappings)
        after=_resolve_image(conn,tenant,device_id,branch_id,table,event.get('after'),event.get('references'),columns_cache,mappings)
        for image in (before,after):
            if image:
                unknown=set(image)-columns-LOCAL_ONLY_FIELDS
                if unknown:raise ERPConflict('ERP row contains fields absent from the server schema')
                _assert_branch_scope(conn,table,image,branch_id,role)
        if remote_id is None:
            if before is not None or after is None:
                raise ERPConflict('ERP update/delete has no proven server row identity')
            values={key:value for key,value in after.items() if key!='id' and key in columns and key not in LOCAL_ONLY_FIELDS}
            if not values:raise ERPConflict('ERP insert has no business fields')
            names=sorted(values);sql='INSERT INTO "'+table+'" ('+','.join('"'+name+'"' for name in names)+') VALUES ('+','.join('%s' for _ in names)+') RETURNING id'
            remote_id=int(conn.execute(sql,tuple(values[name] for name in names)).fetchone()[0])
        else:
            current_row=conn.execute('SELECT * FROM "'+table+'" WHERE id=%s FOR UPDATE',(remote_id,)).fetchone()
            if not current_row:raise ERPConflict('ERP mapped row no longer exists')
            current={key:current_row[key] for key in current_row.keys()} if hasattr(current_row,'keys') else None
            if current is None:raise ERPConflict('ERP requires mapping rows from the API database adapter')
            if before is None and after is not None:
                raise ERPConflict('ERP insert identity already exists on the server')
            if before is not None and not event.get('legacy_delta'):
                for key,value in before.items():
                    if key=='id' or key in LOCAL_ONLY_FIELDS:continue
                    if key not in columns or _normalize(current.get(key))!=_normalize(value):
                        raise ERPConflict('ERP before-image differs from the current server row')
            if after is None:
                conn.execute('DELETE FROM "'+table+'" WHERE id=%s',(remote_id,))
            elif event.get('legacy_delta'):
                delta_fields={key:value for key,value in after.items() if key not in ('id','branch_id')}
                if len(delta_fields)!=1:raise ERPConflict('Legacy ERP delta is ambiguous')
                field,value=next(iter(delta_fields.items()))
                if field not in ('quantity','remaining_quantity','balance','total_purchases'):
                    raise ERPConflict('Legacy ERP delta field is not allowed')
                if not isinstance(value,(int,float)) or not Decimal(str(value)).is_finite():raise ERPConflict('Invalid ERP delta')
                operator='+' if Decimal(str(value))>=0 else '-'
                conn.execute('UPDATE "'+table+'" SET "'+field+'"=COALESCE("'+field+'",0) '+operator+' %s WHERE id=%s',(abs(float(value)),remote_id))
            else:
                values={key:value for key,value in after.items() if key not in ('id',) and key in columns and key not in LOCAL_ONLY_FIELDS}
                changed={key:value for key,value in values.items() if _normalize(current.get(key))!=_normalize(value)}
                if changed:
                    names=sorted(changed);conn.execute('UPDATE "'+table+'" SET '+','.join('"'+key+'"=%s' for key in names)+' WHERE id=%s',tuple(changed[key] for key in names)+(remote_id,))
        _remember(conn,tenant,device_id,table,local_id,remote_id,mappings)
        receipt_mappings.append({'table':table,'local_id':local_id,'remote_id':remote_id})
        touched.append((index,table,remote_id,event))
    from control_services import write_audit_event
    for index,table,remote_id,event in touched:
        image=event.get('after') or event.get('before') or {}
        scoped_branch=branch_id
        event_id=str(uuid.uuid5(uuid.UUID(txn),'erp:'+str(index)))
        fields=sorted(key for key in image if key!='id' and key not in LOCAL_ONLY_FIELDS)
        write_audit_event(conn,'erp_sync_'+('delete' if event.get('after') is None else 'write'),actor_id,
            scoped_branch,table,remote_id,{'fields':fields,'source_transaction_uuid':txn},
            event_uuid=event_id,device_id=device_id)
    receipt_mappings.sort(key=lambda row:(row['table'],row['local_id']))
    conn.execute('''INSERT INTO sherif_sync_erp_receipts
        (tenant_id,transaction_uuid,payload_hash,branch_id,device_id,sync_generation,mappings_json)
        VALUES(%s,%s,%s,%s,%s,%s,%s)''',(tenant,txn,digest,branch_id,device_id,generation,json.dumps(receipt_mappings,separators=(',',':'))))
    return {'transaction_uuid':txn,'payload_hash':digest,'mappings':receipt_mappings,'duplicate':False}

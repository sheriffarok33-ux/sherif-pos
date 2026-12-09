"""Device-scoped delivery and receipt of centrally accepted invoice reversals."""
import json
import uuid
import hashlib


class HistorySyncError(ValueError):
    pass


def ensure_schema(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS sherif_sync_history_receipts(
        tenant_id UUID NOT NULL, request_id UUID NOT NULL, device_id UUID NOT NULL,
        branch_id INTEGER NOT NULL, generation UUID NOT NULL, credit_ids_json TEXT NOT NULL,
        payload_hash CHAR(64) NOT NULL, accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        PRIMARY KEY(tenant_id,request_id))""")
    conn.commit()


def _invoice_dict(row, columns):
    return dict(zip(columns, row))


def page_cancellations(conn, *, tenant_id, branch_id, device_id, generation, after=0, limit=200):
    """Return only central reversal invoices linked to this enrolled device."""
    if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 200:
        raise HistorySyncError('Invalid cancellation cursor')
    state = conn.execute("SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s",
                         (tenant_id, branch_id)).fetchone()
    if not state or str(state[0]) != str(generation):
        raise HistorySyncError('Branch generation mismatch')
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(tenant_id)+':history:'+str(branch_id)+':'+str(device_id),))
    names = ('id','offline_uuid','invoice_number','total_amount','notes','branch_id','source_device_id',
             'user_id','customer_name','customer_phone','payment_method','shift_status','created_at','sold_at','shift_uuid')
    rows = conn.execute("""SELECT id,offline_uuid,invoice_number,total_amount,notes,branch_id,source_device_id,
            user_id,customer_name,customer_phone,payment_method,shift_status,created_at,sold_at,shift_uuid
        FROM invoices WHERE id>%s AND branch_id=%s AND source_device_id=%s
        ORDER BY id LIMIT 2000""", (after, branch_id, device_id)).fetchall()
    records=[]; scanned_after=after
    for raw in rows:
        credit=_invoice_dict(raw,names); scanned_after=int(credit['id'])
        try:
            details=credit['notes'] if isinstance(credit['notes'],dict) else json.loads(credit['notes'] or '{}')
            original_uuid=str(uuid.UUID(str(details.get('reversal_of_uuid'))))
            credit_uuid=str(uuid.UUID(str(credit.get('offline_uuid'))))
            original=conn.execute("""SELECT id,offline_uuid,invoice_number,total_amount,branch_id,source_device_id
                FROM invoices WHERE offline_uuid=%s""", (original_uuid,)).fetchone()
            if not details.get('_administrative_reversal') or not original:
                continue
            if int(original[4])!=branch_id or str(original[5])!=device_id or str(original[1])!=original_uuid:
                continue
            original_total=original[3]
            if str(credit['branch_id'])!=str(branch_id) or credit['source_device_id']!=device_id:
                continue
            from decimal import Decimal
            if Decimal(str(credit['total_amount'])) != -Decimal(str(original_total)):
                continue
        except (ValueError,TypeError,AttributeError,KeyError):
            continue
        credit_id=int(credit.pop('id'))
        record={'offline_uuid':original_uuid,'invoice_id':int(original[0]),
                'invoice_number':original[2] or '', 'original_total':str(original_total),
                'credit_invoice_id':credit_id,'credit_uuid':credit_uuid,
                'credit':credit}
        customer_id=details.get('customer_id')
        if type(customer_id) is int and customer_id>0:
            customer=conn.execute("SELECT id,customer_name,phone,balance,total_purchases FROM customers WHERE id=%s",(customer_id,)).fetchone()
            if customer:
                record['customer_current']={'id':int(customer[0]),'customer_name':customer[1],
                    'phone':customer[2] or '', 'balance':str(customer[3] or 0),
                    'total_purchases':str(customer[4] or 0)}
        records.append(record)
        if len(records)>=limit:
            break
    next_after=(int(records[-1]['credit_invoice_id']) if len(records)>=limit else scanned_after)
    conn.commit()
    return {'device_id':device_id,'branch_id':branch_id,'generation':generation,
            'records':records,'next_after':next_after}


def acknowledge_cancellations(conn, *, tenant_id, branch_id, device_id, generation, body):
    try:
        request_id=str(uuid.UUID(str(body.get('request_id'))))
        supplied_branch=int(body.get('branch_id'))
        supplied_generation=str(uuid.UUID(str(body.get('generation'))))
        ids=body.get('credit_ids')
        if (supplied_branch!=branch_id or supplied_generation!=str(generation) or not isinstance(ids,list)
                or not 1<=len(ids)<=200 or any(type(value) is not int or value<=0 for value in ids)
                or len(set(ids))!=len(ids)):
            raise ValueError
    except (ValueError,TypeError,AttributeError):
        raise HistorySyncError('Invalid cancellation receipt') from None
    ids=sorted(ids)
    payload={'request_id':request_id,'branch_id':branch_id,'generation':str(generation),'credit_ids':ids}
    digest=hashlib.sha256(json.dumps(payload,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(str(tenant_id)+':history-receipt:'+request_id,))
    prior=conn.execute("SELECT device_id,branch_id,generation,credit_ids_json,payload_hash FROM sherif_sync_history_receipts WHERE tenant_id=%s AND request_id=%s FOR UPDATE",(tenant_id,request_id)).fetchone()
    if prior:
        if str(prior[0])!=device_id or int(prior[1])!=branch_id or str(prior[2])!=str(generation) or prior[3]!=json.dumps(ids,separators=(',',':')) or prior[4].strip()!=digest:
            raise HistorySyncError('Cancellation receipt identity conflict')
        conn.commit()
        return {'request_id':request_id,'received':True,'credit_ids':ids,'duplicate':True}
    found=conn.execute("""SELECT id,notes FROM invoices WHERE id=ANY(%s::bigint[]) AND branch_id=%s AND source_device_id=%s
        ORDER BY id""",(ids,branch_id,device_id)).fetchall()
    if [int(row[0]) for row in found]!=ids:
        raise HistorySyncError('Cancellation invoice is outside this device history')
    for row in found:
        try:
            details=row[1] if isinstance(row[1],dict) else json.loads(row[1] or '{}')
        except (TypeError,ValueError):
            raise HistorySyncError('Cancellation invoice evidence is invalid') from None
        if not isinstance(details,dict) or details.get('_administrative_reversal') is not True:
            raise HistorySyncError('Only verified administrative reversals can be acknowledged')
    conn.execute("INSERT INTO sherif_sync_history_receipts(tenant_id,request_id,device_id,branch_id,generation,credit_ids_json,payload_hash) VALUES(%s,%s,%s,%s,%s,%s,%s)",
                 (tenant_id,request_id,device_id,branch_id,generation,json.dumps(ids,separators=(',',':')),digest))
    conn.commit()
    return {'request_id':request_id,'received':True,'credit_ids':ids,'duplicate':False}

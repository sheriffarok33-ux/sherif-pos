"""Atomic, idempotent compensating documents for sales and branch transfers."""
import hashlib
import json
import re
import sqlite3
import uuid
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CENT = Decimal('0.01')
ZERO = Decimal('0')


def _is_sqlite(conn):
    return isinstance(getattr(conn,'_conn',conn),sqlite3.Connection)


def _exec(conn,sql,params=()):
    if _is_sqlite(conn):
        if 'pg_advisory_xact_lock' in sql:
            return conn.execute('SELECT 1')
        sql=re.sub(r'\s+FOR\s+(?:UPDATE|SHARE)\b','',sql,flags=re.I)
    return conn.execute(sql,params)


class CorrectionError(ValueError):
    pass


def ensure_schema(conn):
    from control_services import ensure_governance_schema
    ensure_governance_schema(conn)
    if _is_sqlite(conn):
        tenant_type='TEXT';uuid_type='TEXT';source_type='INTEGER';created_type='TEXT';created_default='CURRENT_TIMESTAMP'
        transfer_id='INTEGER PRIMARY KEY'
    else:
        tenant_type='UUID';uuid_type='UUID';source_type='BIGINT';created_type='TIMESTAMPTZ';created_default='now()'
        transfer_id='BIGSERIAL PRIMARY KEY'
    _exec(conn,f"""CREATE TABLE IF NOT EXISTS sherif_document_correction_requests(
        tenant_id {tenant_type} NOT NULL, request_uuid {uuid_type} NOT NULL, branch_id INTEGER NOT NULL,
        source_kind TEXT NOT NULL, source_id {source_type} NOT NULL, actor_id INTEGER NOT NULL,
        payload_hash CHAR(64) NOT NULL, status TEXT NOT NULL,
        result_json TEXT NOT NULL, created_at {created_type} NOT NULL DEFAULT {created_default},
        PRIMARY KEY(tenant_id,request_uuid))""")
    if _is_sqlite(conn):
        request_columns={row[1] for row in _exec(conn,'PRAGMA table_info(sherif_document_correction_requests)').fetchall()}
        if 'credit_uuid' not in request_columns:_exec(conn,'ALTER TABLE sherif_document_correction_requests ADD COLUMN credit_uuid TEXT')
        if 'amount' not in request_columns:_exec(conn,'ALTER TABLE sherif_document_correction_requests ADD COLUMN amount NUMERIC')
    else:
        _exec(conn,'ALTER TABLE sherif_document_correction_requests ADD COLUMN IF NOT EXISTS credit_uuid UUID')
        _exec(conn,'ALTER TABLE sherif_document_correction_requests ADD COLUMN IF NOT EXISTS amount NUMERIC')
    _exec(conn,"CREATE UNIQUE INDEX IF NOT EXISTS ux_sherif_doc_correction_credit ON sherif_document_correction_requests(tenant_id,credit_uuid) WHERE credit_uuid IS NOT NULL")
    _exec(conn,"""CREATE INDEX IF NOT EXISTS ix_sherif_doc_correction_source
        ON sherif_document_correction_requests(tenant_id,source_kind,source_id,status)""")
    _exec(conn,"""CREATE INDEX IF NOT EXISTS ix_sherif_doc_correction_branch_history
        ON sherif_document_correction_requests(tenant_id,branch_id,created_at,request_uuid)""")
    _exec(conn,f"""CREATE TABLE IF NOT EXISTS sherif_document_correction_lines(
        tenant_id {tenant_type} NOT NULL, request_uuid {uuid_type} NOT NULL, line_key TEXT NOT NULL,
        item_id INTEGER NOT NULL, quantity NUMERIC NOT NULL, amount NUMERIC NOT NULL DEFAULT 0,
        tracked_quantity NUMERIC NOT NULL DEFAULT 0, batch_movements TEXT NOT NULL DEFAULT '[]',
        target_avg_cost_before NUMERIC,
        PRIMARY KEY(tenant_id,request_uuid,line_key),
        FOREIGN KEY(tenant_id,request_uuid) REFERENCES sherif_document_correction_requests(tenant_id,request_uuid) ON DELETE RESTRICT)""")
    if _is_sqlite(conn):
        columns={row[1] for row in _exec(conn,'PRAGMA table_info(sherif_document_correction_lines)').fetchall()}
        if 'batch_movements' not in columns:_exec(conn,"ALTER TABLE sherif_document_correction_lines ADD COLUMN batch_movements TEXT NOT NULL DEFAULT '[]'")
        if 'target_avg_cost_before' not in columns:_exec(conn,'ALTER TABLE sherif_document_correction_lines ADD COLUMN target_avg_cost_before NUMERIC')
    else:
        _exec(conn,"ALTER TABLE sherif_document_correction_lines ADD COLUMN IF NOT EXISTS batch_movements TEXT NOT NULL DEFAULT '[]'")
        _exec(conn,"ALTER TABLE sherif_document_correction_lines ADD COLUMN IF NOT EXISTS target_avg_cost_before NUMERIC")
    _exec(conn,f"""CREATE TABLE IF NOT EXISTS transfer_safety_log(
        id {transfer_id}, transfer_log_id INTEGER NOT NULL UNIQUE,
        signature TEXT NOT NULL, from_branch_id INTEGER NOT NULL, to_branch_id INTEGER NOT NULL,
        username TEXT, payload_json TEXT NOT NULL, created_at {created_type} NOT NULL DEFAULT {created_default},
        is_undone BOOLEAN NOT NULL DEFAULT FALSE, undone_at TIMESTAMPTZ, undone_by TEXT)""")


def _d(value, label):
    try: result=Decimal(str(value))
    except (InvalidOperation,TypeError,ValueError): raise CorrectionError('Invalid '+label) from None
    if not result.is_finite(): raise CorrectionError('Invalid '+label)
    return result


def _json(value):
    try: result=value if isinstance(value,dict) else json.loads(value or '{}')
    except (ValueError,TypeError): raise CorrectionError('Source document details are invalid') from None
    if not isinstance(result,dict): raise CorrectionError('Source document details are invalid')
    return result


def _digest(value):
    raw=json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':'),default=str)
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def _prior_lines(conn,tenant,kind,source_id):
    rows=_exec(conn,"""SELECT l.line_key,l.item_id,SUM(l.quantity),SUM(l.amount),SUM(l.tracked_quantity)
        FROM sherif_document_correction_lines l JOIN sherif_document_correction_requests r
          ON r.tenant_id=l.tenant_id AND r.request_uuid=l.request_uuid
        WHERE l.tenant_id=? AND r.source_kind=? AND r.source_id=? AND r.status='applied'
        GROUP BY l.line_key,l.item_id""",(tenant,kind,source_id)).fetchall()
    return {str(r[0]):{'item_id':int(r[1]),'quantity':_d(r[2] or 0,'quantity'),
                       'amount':_d(r[3] or 0,'amount'),'tracked':_d(r[4] or 0,'tracked quantity')} for r in rows}


def _transfer_history(conn,tenant,source_id,line_key):
    rows=_exec(conn,"""SELECT l.quantity,l.tracked_quantity,l.batch_movements,l.target_avg_cost_before
        FROM sherif_document_correction_lines l JOIN sherif_document_correction_requests r
          ON r.tenant_id=l.tenant_id AND r.request_uuid=l.request_uuid
        WHERE l.tenant_id=? AND r.source_kind='transfer' AND r.source_id=? AND r.status='applied' AND l.line_key=?
        ORDER BY r.created_at,r.request_uuid""",(tenant,source_id,line_key)).fetchall()
    result=[]
    for row in rows:
        try: movements=row[2] if isinstance(row[2],list) else json.loads(row[2] or '[]')
        except (ValueError,TypeError): raise CorrectionError('Transfer correction stock history is invalid') from None
        result.append({'quantity':_d(row[0],'correction quantity'),'tracked':_d(row[1] or 0,'tracked correction'),
                       'movements':movements,'target_avg':row[3]})
    return result


def _sale_source(conn,branch,number,lock=False):
    row=_exec(conn,"""SELECT id,branch_id,invoice_number,offline_uuid,total_amount,payment_method,notes,
        user_id,customer_name,customer_phone,shift_status,created_at,sold_at,shift_uuid,source_device_id
        FROM invoices WHERE branch_id=? AND invoice_number=?"""+(' FOR UPDATE' if lock else ''),(branch,str(number))).fetchone()
    if not row: raise CorrectionError('Original sales invoice was not found in this branch')
    source=dict(zip(('id','branch_id','invoice_number','offline_uuid','total_amount','payment_method','notes','user_id',
                     'customer_name','customer_phone','shift_status','created_at','sold_at','shift_uuid','source_device_id'),row))
    details=_json(source['notes']); lines=details.get('items')
    if not isinstance(lines,list) or not lines: raise CorrectionError('Original invoice has no verifiable item lines')
    return source,details,lines


def _transfer_source(conn,branch,number,lock=False):
    row=_exec(conn,"""SELECT id,from_branch_id,to_branch_id,items_details,status,created_by,transfer_date
        FROM transfer_logs WHERE id=?"""+(' FOR UPDATE' if lock else ''),(int(number),)).fetchone()
    if not row or int(row[2] or 0)!=branch: raise CorrectionError('Original transfer is not in this branch')
    status=str(row[4] or '')
    if status!='مكتملة' and not status.startswith('مكتملة ومستلمة بواسطة الكاشير:'):
        raise CorrectionError('Transfer must be received and not already cancelled before correction')
    log=_exec(conn,'SELECT id,payload_json,is_undone FROM transfer_safety_log WHERE transfer_log_id=? FOR UPDATE',(int(row[0]),)).fetchone()
    if not log or bool(log[2]): raise CorrectionError('Transfer has no reversible stock evidence')
    payload=_json(log[1]);items=payload.get('items')
    if not isinstance(items,list) or not items: raise CorrectionError('Transfer stock evidence is incomplete')
    return dict(zip(('id','from_branch_id','to_branch_id','items_details','status','created_by','transfer_date'),row)),payload,items


def _line_key(index,item_id): return f'line:{index}:{int(item_id)}'


def _extra_target_item(conn,source_item_id,warehouse_branch,target_branch):
    source=_exec(conn,'SELECT item_name,item_code FROM items WHERE id=? AND branch_id=?',(source_item_id,warehouse_branch)).fetchone()
    if not source or not str(source[1] or '').strip():
        raise CorrectionError('Additional transfer item has no stable item code')
    targets=_exec(conn,'SELECT id,item_name FROM items WHERE branch_id=? AND item_code=? ORDER BY id LIMIT 2',
                         (target_branch,str(source[1]).strip())).fetchall()
    if len(targets)!=1:
        raise CorrectionError('Additional transfer item must match exactly one item code in the receiving branch')
    return {'source_item_id':int(source_item_id),'target_item_id':int(targets[0][0]),
            'source_name':str(source[0] or ''),'target_name':str(targets[0][1] or ''),'item_code':str(source[1]).strip()}


def preview(conn,tenant_id,actor_id,kind,branch_id,source_number):
    ensure_schema(conn)
    if kind not in ('sale','transfer') or int(branch_id)<=0: raise CorrectionError('Invalid correction scope')
    if kind=='sale':
        source,details,raw_lines=_sale_source(conn,int(branch_id),source_number)
        try:original_invoice_uuid=str(uuid.UUID(str(source['offline_uuid'])))
        except (ValueError,TypeError,AttributeError):raise CorrectionError('Original invoice has no stable synchronization identity') from None
        source_id=int(source['id']); prior=_prior_lines(conn,str(tenant_id),kind,source_id)
        lines=[]
        for index,line in enumerate(raw_lines):
            try:item_id=int(line.get('id'));qty=_d(line.get('qty'),'quantity');price=_d(line.get('price'),'price')
            except (TypeError,ValueError,AttributeError): continue
            if item_id<=0 or qty<=0 or price<0: continue
            key=_line_key(index,item_id);used=prior.get(key,{}).get('quantity',ZERO)
            lines.append({'key':key,'item_id':item_id,'stock_tracked':item_id!=99999,'name':str(line.get('name') or '')[:160],
                'quantity':str(qty),'remaining':str(max(ZERO,qty-used)),'price':str(price)})
        gross=_d(details.get('gross_total') or sum((_d(x['quantity'],'quantity')*_d(x['price'],'price') for x in lines),ZERO),'gross total')
        fingerprint=_digest({'kind':kind,'source_id':source_id,'invoice_uuid':original_invoice_uuid,
            'number':str(source['invoice_number'] or ''),'total':str(source['total_amount'] or 0),
            'payment':source['payment_method'],'notes':details,'prior':{k:{n:str(v) for n,v in row.items()} for k,row in sorted(prior.items())}})
        treasuries=[]
        if 'آجل' not in str(source['payment_method'] or ''):
            treasuries=[{'id':int(r[0]),'treasury_name':r[1]} for r in _exec(conn,
                'SELECT id,treasury_name FROM treasuries WHERE is_active=TRUE AND (branch_id=? OR treasury_type=?) ORDER BY id',
                (branch_id,'company')).fetchall()]
        return {'kind':kind,'branch_id':int(branch_id),'source_id':source_id,'source_number':source['invoice_number'],
            'source_fingerprint':fingerprint,'status':'قابلة للتصحيح','items':lines,'original_total':str(source['total_amount'] or 0),
            'payment_method':source['payment_method'],'treasuries':treasuries,'extra_candidates':[]}
    source,payload,raw_items=_transfer_source(conn,int(branch_id),source_number)
    source_id=int(source['id']);prior=_prior_lines(conn,str(tenant_id),kind,source_id);lines=[]
    included=set()
    source_rows=_exec(conn,'SELECT id,item_name,item_code FROM items WHERE branch_id=?',(int(source['from_branch_id']),)).fetchall()
    source_items={int(r[0]):{'name':str(r[1] or ''),'code':str(r[2] or '')} for r in source_rows}
    target_rows=_exec(conn,'SELECT id,item_name,item_code FROM items WHERE branch_id=? AND item_code IS NOT NULL',(int(source['to_branch_id']),)).fetchall()
    target_codes={}
    for row in target_rows:target_codes.setdefault(str(row[2]).strip(),[]).append({'id':int(row[0]),'name':str(row[1] or '')})
    for index,item in enumerate(raw_items):
        item_id=int(item.get('source_item_id') or 0);qty=_d(item.get('qty'),'quantity')
        if item_id<=0 or qty<=0: raise CorrectionError('Transfer stock evidence is invalid')
        key=_line_key(index,item_id);included.add(item_id);adjustment=prior.get(key,{}).get('quantity',ZERO)
        current=max(ZERO,qty-adjustment)
        item_row=source_items.get(item_id)
        lines.append({'key':key,'item_id':item_id,'name':str(item_row['name'] if item_row else item.get('name') or '')[:160],
                      'quantity':str(qty),'remaining':str(current),'price':'0'})
    extra_candidates=[]
    if source.get('from_branch_id'):
        for item_id,item in source_items.items():
            code=item['code'].strip()
            if item_id in included or not code or len(target_codes.get(code,[]))!=1:continue
            extra_candidates.append({'source_item_id':item_id,'name':item['name'],'item_code':item['code']})
            if len(extra_candidates)>=500:break
    extra_keys=_exec(conn,"""SELECT DISTINCT l.line_key,l.item_id
        FROM sherif_document_correction_lines l JOIN sherif_document_correction_requests r
          ON r.tenant_id=l.tenant_id AND r.request_uuid=l.request_uuid
        WHERE l.tenant_id=? AND r.source_kind='transfer' AND r.source_id=? AND r.status='applied'
          AND LEFT(l.line_key,6)='extra:' ORDER BY l.line_key""",(str(tenant_id),source_id)).fetchall()
    for extra_key,source_item_id in extra_keys:
        key=str(extra_key);effect=prior.get(key,{}).get('quantity',ZERO)
        delivered=max(ZERO,-effect)
        if delivered<=0:continue
        source_item=source_items.get(int(source_item_id));matches=target_codes.get(source_item['code'].strip(),[]) if source_item and source_item['code'].strip() else []
        if len(matches)!=1:raise CorrectionError('Previously added transfer item no longer has a unique receiving item match')
        lines.append({'key':key,'item_id':int(source_item_id),'source_item_id':int(source_item_id),
            'target_item_id':matches[0]['id'],'name':matches[0]['name'],'source_name':source_item['name'],
            'quantity':'0','remaining':str(delivered),'price':'0','is_correction_addition':True})
    fingerprint=_digest({'kind':kind,'source_id':source_id,'from':source['from_branch_id'],'to':source['to_branch_id'],
        'payload':payload,'status':source['status'],'prior':{k:{n:str(v) for n,v in row.items()} for k,row in sorted(prior.items())}})
    return {'kind':kind,'branch_id':int(branch_id),'source_id':source_id,'source_number':str(source_id),
        'source_fingerprint':fingerprint,'status':source['status'],'items':lines,'payment_method':'تحويل داخلي',
        'treasuries':[],'extra_candidates':extra_candidates}


def _adjust_stock(conn,branch,item_id,delta,reason,request_id,expiry=None):
    item=_exec(conn,'SELECT item_name,quantity,avg_cost FROM items WHERE id=? AND branch_id=? FOR UPDATE',(item_id,branch)).fetchone()
    if not item: raise CorrectionError('Corrected stock item is not in the expected branch')
    current=_d(item[1] or 0,'stock');new=current+delta
    if new < 0: raise CorrectionError('Correction exceeds available stock')
    _exec(conn,'UPDATE items SET quantity=? WHERE id=? AND branch_id=?',(float(new),item_id,branch))
    _exec(conn,"INSERT INTO stock_adjustments(branch_id,item_id,item_name,quantity,adjustment_type,loss_or_gain_value,notes) VALUES(?,?,?,?,?,?,?)",
        (branch,item_id,item[0],float(delta),'تصحيح مستند',0,'request:'+request_id+' '+reason[:120]))
    if expiry:
        from datetime import date
        parsed=date.fromisoformat(str(expiry))
        if parsed<date.today(): raise CorrectionError('Returned stock expiry date is in the past')
        _exec(conn,"INSERT INTO inventory_batches(item_id,branch_id,quantity,remaining_quantity,expiry_date,unit_cost,source_type) VALUES(?,?,?,?,?,?,?)",
            (item_id,branch,float(delta),float(delta),parsed.isoformat(),float(item[2] or 0),'document_correction'))
    return _d(item[2] or 0,'unit cost')


def apply(conn,tenant_id,actor,body):
    ensure_schema(conn)
    try: request_id=str(uuid.UUID(str(body.get('transaction_uuid'))))
    except (ValueError,TypeError,AttributeError): raise CorrectionError('Invalid correction request identity') from None
    digest=_digest(body)
    _exec(conn,'SELECT pg_advisory_xact_lock(hashtext(?))',(str(tenant_id)+':doc-correction:'+request_id,))
    prior=_exec(conn,'SELECT payload_hash,status,result_json FROM sherif_document_correction_requests WHERE tenant_id=? AND request_uuid=? FOR UPDATE',(tenant_id,request_id)).fetchone()
    if prior:
        if prior[0].strip()!=digest: raise CorrectionError('Correction identity reused with different content')
        if prior[1]=='cancelled': raise CorrectionError('Correction was cancelled before acceptance')
        result=_json(prior[2]);result['duplicate']=True;return result
    branch=int(body.get('branch_id') or 0);kind=str(body.get('kind') or '')
    if branch!=int(actor['branch_id']) or int(body.get('actor_id') or 0)!=int(actor['id']): raise PermissionError('Correction actor or branch mismatch')
    if actor.get('role') not in ('Super_Admin','Admin','Manager'): raise PermissionError('Manager approval required')
    if body.get('stock_verified') is not True or not str(body.get('reason') or '').strip(): raise CorrectionError('Stock verification and a reason are required')
    _exec(conn,'SELECT pg_advisory_xact_lock(hashtext(?))',(str(tenant_id)+':document:'+kind+':'+str(branch)+':'+str(body.get('source_number')),))
    view=preview(conn,tenant_id,actor['id'],kind,branch,body.get('source_number'))
    if view['source_fingerprint']!=body.get('source_fingerprint'): raise CorrectionError('Source document changed; refresh preview')
    if kind=='sale':
        result=_apply_sale(conn,tenant_id,actor,body,view,request_id,digest)
    elif kind=='transfer':
        result=_apply_transfer(conn,tenant_id,actor,body,view,request_id,digest)
    else: raise CorrectionError('Unsupported document correction kind')
    return result


def _apply_sale(conn,tenant,actor,body,view,request_id,digest):
    mode=body.get('mode')
    if mode not in ('return','cancel'): raise CorrectionError('Invalid sales correction mode')
    source,details,raw_lines=_sale_source(conn,view['branch_id'],body.get('source_number'),lock=True)
    amounts=body.get('quantities');expiries=body.get('expiry_dates') or {}
    if not isinstance(amounts,dict) or not isinstance(expiries,dict): raise CorrectionError('Invalid return quantities')
    prior=_prior_lines(conn,str(tenant),'sale',int(source['id']));raw_by_key={}
    for index,line in enumerate(raw_lines):
        if not isinstance(line,dict):continue
        try:item_id=int(line.get('id'));sold=_d(line.get('qty'),'sold quantity');price=_d(line.get('price'),'sale price')
        except (TypeError,ValueError,AttributeError):continue
        if item_id>0 and sold>0 and price>=0:raw_by_key[_line_key(index,item_id)]=(index,line)
    if not amounts or set(amounts)-set(raw_by_key): raise CorrectionError('Return references unknown invoice lines')
    if mode=='cancel' and set(amounts)!=set(raw_by_key):raise CorrectionError('Full invoice cancellation must include every invoice line')
    gross=_d(details.get('gross_total') or 0,'gross total');total=_d(source['total_amount'] or 0,'invoice total')
    if gross<=0:gross=sum((_d(x.get('qty'),'sold quantity')*_d(x.get('price'),'sale price') for x in raw_lines if isinstance(x,dict)),ZERO)
    if gross<=0: raise CorrectionError('Invoice gross total is unavailable')
    gross_return=ZERO;line_results=[]
    original_net_by_key={};eligible=[]
    for index,line in enumerate(raw_lines):
        if not isinstance(line,dict):continue
        try:item_id=int(line.get('id'));sold=_d(line.get('qty'),'sold quantity');price=_d(line.get('price'),'sale price')
        except (TypeError,ValueError,AttributeError):continue
        if item_id<=0 or sold<=0 or price<0:continue
        key=_line_key(index,item_id);eligible.append((key,sold*price))
    allocated=ZERO
    for position,(key,line_gross) in enumerate(eligible):
        if position==len(eligible)-1:net=total-allocated
        else:net=(line_gross*total/gross).quantize(CENT,rounding=ROUND_HALF_UP);allocated+=net
        if net<0:raise CorrectionError('Invoice value allocation is invalid')
        original_net_by_key[key]=net
    for key,raw_qty in amounts.items():
        qty=_d(raw_qty,'return quantity')
        if qty<=0: continue
        _,line=raw_by_key[key];item_id=int(line['id']);sold=_d(line.get('qty'),'sold quantity');price=_d(line.get('price'),'sale price')
        remain=sold-prior.get(key,{}).get('quantity',ZERO)
        if mode=='cancel' and qty!=remain:raise CorrectionError('Full invoice cancellation must return every remaining line quantity')
        if qty>remain: raise CorrectionError('Return exceeds the unreturned invoice quantity')
        gross_line=qty*price;gross_return+=gross_line
        line_results.append((key,item_id,qty,gross_line,line))
    if not line_results: raise CorrectionError('No positive return quantity was supplied')
    refund=ZERO;line_amounts=[]
    for key,item_id,qty,amount,line in line_results:
        sold=_d(line.get('qty'),'sold quantity');price=_d(line.get('price'),'sale price')
        original_net=original_net_by_key.get(key)
        if original_net is None:raise CorrectionError('Invoice line value cannot be allocated safely')
        previously=prior.get(key,{}).get('amount',ZERO);already=prior.get(key,{}).get('quantity',ZERO)
        remaining_value=original_net-previously
        net=remaining_value if qty>=sold-already else min(remaining_value,(amount*total/gross).quantize(CENT,rounding=ROUND_HALF_UP))
        if net<0: raise CorrectionError('Return value exceeds the remaining invoice value')
        line_amounts.append(net);refund+=net
    if refund<=0: raise CorrectionError('Return value must be positive')
    credit_uuid=str(uuid.uuid5(uuid.UUID(request_id),'credit-invoice'))
    doc_number='RET-'+str(view['branch_id'])+'-'+uuid.UUID(request_id).hex[:12].upper()
    credit_items=[];refund_treasury_id=None;refund_treasury_name=None;refund_treasury_type=None
    for index,(key,item_id,qty,amount,line) in enumerate(line_results):
        net=line_amounts[index]
        expiry=expiries.get(key);unit_cost=None
        if item_id!=99999:unit_cost=float(_adjust_stock(conn,view['branch_id'],item_id,qty,str(body['reason']),request_id,expiry))
        credit_items.append(dict(id=item_id,name=str(line.get('name') or ''),code=str(line.get('code') or ''),qty=-float(qty),
            price=float(line.get('price') or 0),total=-float(net),expiry_date=expiry,unit_cost=unit_cost))
    payment=str(source['payment_method'] or '')
    if 'آجل' in payment:
        customer_id=details.get('customer_id')
        if type(customer_id) is not int: raise CorrectionError('Credit invoice has no linked customer')
        customer=_exec(conn,'SELECT id FROM customers WHERE id=? FOR UPDATE',(customer_id,)).fetchone()
        if not customer: raise CorrectionError('Original customer account is unavailable')
        _exec(conn,'UPDATE customers SET balance=COALESCE(balance,0)-?,total_purchases=COALESCE(total_purchases,0)-? WHERE id=?',(float(refund),float(refund),customer_id))
    else:
        treasury_id=body.get('treasury_id')
        if type(treasury_id) is not int: raise CorrectionError('Refund treasury is required')
        treasury=_exec(conn,'SELECT id,treasury_name FROM treasuries WHERE id=? AND is_active=TRUE AND (branch_id=? OR treasury_type=?) FOR UPDATE',(treasury_id,view['branch_id'],'company')).fetchone()
        if not treasury: raise CorrectionError('Refund treasury is not active for this branch')
        refund_treasury_id=int(treasury[0]);refund_treasury_name=str(treasury[1])
        refund_treasury_type=str(conn.execute('SELECT treasury_type FROM treasuries WHERE id=?',(refund_treasury_id,)).fetchone()[0])
        _exec(conn,"INSERT INTO treasury_movements(treasury_id,movement_type,amount,voucher_no,description,user_id,branch_id,payment_method,movement_date,source_type,source_ref) VALUES(?,?,?,?,?,?,?,?,CURRENT_DATE,?,?)",
            (treasury_id,'رد مبيعات',-float(refund),doc_number,'مرتجع للفاتورة '+str(source['invoice_number']),int(actor['id']),view['branch_id'],payment,'document_correction',request_id))
    credit_notes={'_administrative_reversal':True,'reversal_of_uuid':str(source['offline_uuid'] or ''),'correction_uuid':request_id,
        'source_invoice_number':str(source['invoice_number'] or ''),'reason':str(body['reason'])[:500],'items':credit_items,
        'gross_total':-float(gross_return),'final_total':-float(refund),'customer_id':details.get('customer_id'),
        'refund_treasury_id':refund_treasury_id,'refund_treasury_name':refund_treasury_name,
        'refund_treasury_type':refund_treasury_type,'refund_amount':float(refund)}
    _exec(conn,"""INSERT INTO invoices(branch_id,user_id,customer_name,customer_phone,total_amount,payment_method,notes,shift_status,
        offline_uuid,invoice_number,shift_uuid,source_device_id,sold_at,sync_generation,created_at)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,CURRENT_TIMESTAMP,NULL,CURRENT_TIMESTAMP)""",
        (view['branch_id'],int(actor['id']),source['customer_name'],source['customer_phone'], -float(refund),payment,
         json.dumps(credit_notes,ensure_ascii=False,separators=(',',':')),source['shift_status'],credit_uuid,doc_number,source['shift_uuid'],source['source_device_id']))
    sale_changes=[]
    for (key,item_id,qty,amount,line),net in zip(line_results,line_amounts):
        remaining=_d(line.get('qty'),'sold quantity')-prior.get(key,{}).get('quantity',ZERO)
        sale_changes.append({'line_key':key,'quantity_delta':str(-qty),'value_delta':str(-net),
            'before':{'remaining':str(remaining)},'after':{'remaining':str(remaining-qty)}})
    result={'transaction_uuid':request_id,'payload_hash':digest,'mappings':[],'kind':'sale','source_number':source['invoice_number'],
            'document_number':doc_number,'amount':str(refund),'credit_uuid':credit_uuid,
            'cancelled':all(prior.get(key,{}).get('quantity',ZERO)+_d(amounts.get(key,0),'return quantity')>=_d(line.get('qty'),'sold quantity')
                            for key,(_,line) in raw_by_key.items()) and refund==total,
            'reason':str(body['reason'])[:500],'changes':sale_changes,'duplicate':False}
    _store_request_and_lines(conn,tenant,actor,body,view,request_id,digest,result,
        [(line_results[i][0],line_results[i][1],line_results[i][2],line_amounts[i],ZERO,[],None) for i in range(len(line_results))])
    from control_services import write_audit_event
    write_audit_event(conn,'document_correction_applied',int(actor['id']),view['branch_id'],'invoice',source['id'],
        {'amount':str(refund),'reason_code':'sale_return','source_transaction_uuid':request_id},event_uuid=request_id)
    return result


def _return_transfer_item(conn,tenant,source,item,line_key,qty,prior,request_id,reason):
    src=int(item['source_item_id']);dst=int(item['target_item_id']);branch=int(source['to_branch_id']);warehouse=int(source['from_branch_id'])
    s=_exec(conn,'SELECT item_name,quantity,avg_cost FROM items WHERE id=? AND branch_id=? FOR UPDATE',(src,warehouse)).fetchone()
    t=_exec(conn,'SELECT item_name,quantity,avg_cost FROM items WHERE id=? AND branch_id=? FOR UPDATE',(dst,branch)).fetchone()
    if not s or not t or _d(t[1] or 0,'target stock')<qty: raise CorrectionError('Returned transfer quantity exceeds current branch stock')
    original=list(item.get('batch_movements') or []);orig=_d(item.get('qty') or 0,'transfer quantity')
    tracked_total=sum((_d(m.get('quantity'),'batch movement') for m in original),ZERO)
    untracked=orig-tracked_total
    if untracked<0:raise CorrectionError('Transfer batch evidence exceeds original quantity')
    effects=_transfer_history(conn,str(tenant),int(source['id']),line_key)
    movement_capacity={}
    movement_order=[]
    for move in original:
        bid=move.get('target_batch_id');source_bid=move.get('source_batch_id');amount=_d(move.get('quantity'),'batch movement')
        if amount>0 and (bid is None or source_bid is None):raise CorrectionError('Original tracked transfer batch evidence is incomplete')
        if bid is not None:
            key=str(bid)
            if key not in movement_capacity:movement_capacity[key]={'target_batch_id':bid,'source_batch_id':source_bid,'quantity':ZERO}
            movement_capacity[key]['quantity']+=amount
            if key not in movement_order:movement_order.append(key)
    first_target_avg=None
    for effect in effects:
        q=effect['quantity'];tracked_effect=effect['tracked'];moves=effect['movements']
        if q<0:
            add=-q;tracked_add=-tracked_effect
            if tracked_add<0 or tracked_add>add:raise CorrectionError('Additional transfer batch history is inconsistent')
            if tracked_add and not moves:raise CorrectionError('Tracked additional stock cannot be reversed safely')
            untracked+=add-tracked_add
            for move in moves:
                bid=move.get('target_batch_id');source_bid=move.get('source_batch_id');amount=_d(move.get('quantity'),'added batch movement')
                if amount>0 and (bid is None or source_bid is None):raise CorrectionError('Added tracked transfer batch evidence is incomplete')
                if bid is None:continue
                key=str(bid)
                if key not in movement_capacity:movement_capacity[key]={'target_batch_id':bid,'source_batch_id':source_bid,'quantity':ZERO}
                movement_capacity[key]['quantity']+=amount
                if key not in movement_order:movement_order.append(key)
            if effect['target_avg'] is not None and first_target_avg is None:first_target_avg=effect['target_avg']
        elif q>0:
            returned_tracked=tracked_effect
            returned_untracked=q-returned_tracked
            if returned_tracked<0 or returned_untracked<0 or returned_untracked>untracked:
                raise CorrectionError('Prior transfer correction stock history is inconsistent')
            untracked-=returned_untracked
            for move in moves:
                bid=move.get('target_batch_id');amount=_d(move.get('quantity'),'returned batch movement')
                if bid is None:continue
                key=str(bid)
                if key not in movement_capacity or movement_capacity[key]['quantity']<amount:
                    raise CorrectionError('Prior batch reversal exceeds delivered batch history')
                movement_capacity[key]['quantity']-=amount
    if untracked<0:raise CorrectionError('Untracked transfer history is inconsistent')
    untracked_take=min(qty,untracked);need=qty-untracked_take;tracked=ZERO
    cost_total=untracked_take*_d(s[2] or 0,'unit cost');reversed=[]
    for key in movement_order:
        movement=movement_capacity[key];capacity=movement['quantity']
        if need<=0 or capacity<=0:continue
        target_batch=movement['target_batch_id'];source_batch=movement['source_batch_id']
        batch=_exec(conn,'SELECT remaining_quantity FROM inventory_batches WHERE id=? FOR UPDATE',(target_batch,)).fetchone()
        src_batch=_exec(conn,'SELECT unit_cost FROM inventory_batches WHERE id=? FOR UPDATE',(source_batch,)).fetchone() if source_batch is not None else None
        if not batch or (source_batch is not None and not src_batch):raise CorrectionError('Transfer batch evidence is no longer available')
        available=min(capacity,_d(batch[0] if batch else 0,'batch stock'))
        take=min(need,available)
        if take>0:
            _exec(conn,'UPDATE inventory_batches SET remaining_quantity=remaining_quantity-? WHERE id=?',(float(take),target_batch))
            if source_batch is not None:_exec(conn,'UPDATE inventory_batches SET remaining_quantity=remaining_quantity+? WHERE id=?',(float(take),source_batch))
            tracked+=take;need-=take;cost_total+=take*_d(src_batch[0] if src_batch else s[2] or 0,'batch cost')
            reversed.append({'source_batch_id':source_batch,'target_batch_id':target_batch,'quantity':float(take)})
    if need>0: raise CorrectionError('Returned quantity includes tracked stock already consumed')
    new_source=_d(s[1] or 0,'source stock')+qty;new_target=_d(t[1] or 0,'target stock')-qty
    old_cost=_d(s[2] or 0,'source cost');new_avg=((_d(s[1] or 0,'source stock')*old_cost)+cost_total)/new_source if new_source else old_cost
    _exec(conn,'UPDATE items SET quantity=?,avg_cost=? WHERE id=? AND branch_id=?',(float(new_source),float(new_avg),src,warehouse))
    baseline=item.get('target_avg_cost_before')
    if baseline is None:baseline=first_target_avg
    target_avg=baseline if new_target==0 else t[2]
    _exec(conn,'UPDATE items SET quantity=?,avg_cost=COALESCE(?,avg_cost) WHERE id=? AND branch_id=?',(float(new_target),target_avg,dst,branch))
    for bid, iid, bname, delta in ((warehouse,src,s[0],qty),(branch,dst,t[0],-qty)):
        _exec(conn,'INSERT INTO stock_adjustments(branch_id,item_id,item_name,quantity,adjustment_type,loss_or_gain_value,notes) VALUES(?,?,?,?,?,?,?)',
            (bid,iid,bname,float(delta),'تصحيح تزويد',0,'request:'+request_id+' '+reason[:120]))
    return tracked,reversed


def _apply_transfer(conn,tenant,actor,body,view,request_id,digest):
    mode=body.get('mode')
    if mode not in ('return','correct','cancel'): raise CorrectionError('Invalid transfer correction mode')
    source,payload,raw_items=_transfer_source(conn,view['branch_id'],body.get('source_number'),lock=True)
    prior=_prior_lines(conn,str(tenant),'transfer',int(source['id']));requested=body.get('quantities') or {}
    if not isinstance(requested,dict): raise CorrectionError('Invalid transfer quantities')
    changes=[];desired_by_key={};change_summaries=[]
    extra_items=body.get('extra_items') or []
    if not isinstance(extra_items,list):raise CorrectionError('Invalid additional transfer items')
    if extra_items and mode!='correct':raise CorrectionError('Additional items are only valid for transfer corrections')
    effective={}
    for index,item in enumerate(raw_items):
        key=_line_key(index,int(item['source_item_id']))
        effective[key]=(item,int(item['source_item_id']),_d(item['qty'],'transfer quantity'))
    prior_extra=_exec(conn,"""SELECT DISTINCT l.line_key,l.item_id FROM sherif_document_correction_lines l
        JOIN sherif_document_correction_requests r ON r.tenant_id=l.tenant_id AND r.request_uuid=l.request_uuid
        WHERE l.tenant_id=? AND r.source_kind='transfer' AND r.source_id=? AND r.status='applied' AND LEFT(l.line_key,6)='extra:'""",
        (str(tenant),int(source['id']))).fetchall()
    extra_source_ids={int(row[1]) for row in prior_extra}
    for entry in extra_items:
        if not isinstance(entry,dict):raise CorrectionError('Invalid additional item entry')
        try:extra_source_ids.add(int(entry.get('source_item_id')))
        except (ValueError,TypeError):raise CorrectionError('Invalid additional item identity') from None
    for source_item_id in extra_source_ids:
        key='extra:'+str(source_item_id);mapped=_extra_target_item(conn,source_item_id,int(source['from_branch_id']),int(source['to_branch_id']))
        effective[key]=({'source_item_id':source_item_id,'target_item_id':mapped['target_item_id'],'qty':0,
                         'batch_movements':[],'target_avg_cost_before':None},source_item_id,ZERO)
    add_quantities={}
    for entry in extra_items:
        source_item_id=int(entry['source_item_id']);qty=_d(entry.get('quantity'),'additional quantity')
        if qty<0:raise CorrectionError('Additional transfer quantity cannot be negative')
        if qty==0:continue
        key='extra:'+str(source_item_id);add_quantities[key]=add_quantities.get(key,ZERO)+qty
    if set(requested)-set(effective):raise CorrectionError('Correction references an unknown transfer line')
    if len({int(entry['source_item_id']) for entry in extra_items})!=len(extra_items):
        raise CorrectionError('Additional item is repeated in the correction request')
    for key,(item,source_item_id,orig) in effective.items():
        prior_line=prior.get(key,{})
        delivered=max(ZERO,orig-prior_line.get('quantity',ZERO))
        if mode=='cancel':desired=ZERO
        elif mode=='correct':desired=_d(requested.get(key,delivered),'correct quantity')+add_quantities.get(key,ZERO)
        else:
            returned=_d(requested.get(key,0),'return quantity')
            if returned>delivered:raise CorrectionError('Return exceeds remaining transfer quantity')
            desired=delivered-returned
        if desired<0 or desired>Decimal('1000000000'):raise CorrectionError('Invalid corrected transfer quantity')
        delta=delivered-desired
        if delta:
            change_summaries.append({'line_key':key,'quantity_delta':str(-delta),'value_delta':'0',
                'before':{'remaining':str(delivered)},'after':{'remaining':str(desired)}})
        if delta>0:
            tracked,reversed=_return_transfer_item(conn,tenant,source,item,key,delta,prior_line,request_id,str(body['reason']))
            changes.append((key,source_item_id,delta,ZERO,tracked,reversed,None))
            desired_by_key[key]=desired
        elif delta<0:
            add=-delta;warehouse=int(source['from_branch_id']);branch=int(source['to_branch_id']);src=source_item_id;dst=int(item['target_item_id'])
            s=_exec(conn,'SELECT quantity,avg_cost FROM items WHERE id=? AND branch_id=? FOR UPDATE',(src,warehouse)).fetchone()
            t=_exec(conn,'SELECT quantity,avg_cost FROM items WHERE id=? AND branch_id=? FOR UPDATE',(dst,branch)).fetchone()
            if not s or not t or _d(s[0] or 0,'source stock')<add:raise CorrectionError('Warehouse stock is insufficient for the correction')
            from database import move_inventory_batches
            moves=move_inventory_batches(conn,src,warehouse,dst,branch,float(add))
            old_t=_d(t[0] or 0,'target stock');unit=_d(s[1] or 0,'unit cost');new_t=old_t+add
            tracked=sum((_d(m.get('quantity'),'batch quantity') for m in moves),ZERO);cost_value=(add-tracked)*unit
            for movement in moves:
                batch_cost=_exec(conn,'SELECT unit_cost FROM inventory_batches WHERE id=? FOR UPDATE',(movement.get('source_batch_id'),)).fetchone()
                if not batch_cost:raise CorrectionError('Source inventory batch disappeared during correction')
                cost_value+=_d(movement['quantity'],'batch quantity')*_d(batch_cost[0] or 0,'batch cost')
            avg=((old_t*_d(t[1] or 0,'target cost'))+cost_value)/new_t if new_t else _d(t[1] or 0,'target cost')
            _exec(conn,'UPDATE items SET quantity=quantity-? WHERE id=? AND branch_id=?',(float(add),src,warehouse))
            _exec(conn,'UPDATE items SET quantity=?,avg_cost=? WHERE id=? AND branch_id=?',(float(new_t),float(avg),dst,branch))
            baseline=item.get('target_avg_cost_before')
            if baseline is None:
                old_baseline=next((x['target_avg'] for x in _transfer_history(conn,str(tenant),int(source['id']),key) if x['quantity']<0 and x['target_avg'] is not None),None)
                baseline=old_baseline if old_baseline is not None else t[1]
            changes.append((key,src,-add,ZERO,-tracked,moves,baseline))
            desired_by_key[key]=desired
        else:desired_by_key[key]=desired
    fully_reversed=all(q==0 for q in desired_by_key.values())
    result={'transaction_uuid':request_id,'payload_hash':digest,'mappings':[],'kind':'transfer','source_number':str(source['id']),
            'original_transfer_id':int(source['id']),
            'document_number':'TRC-'+uuid.UUID(request_id).hex[:12].upper(),'amount':None,
            'cancelled':mode=='cancel' or fully_reversed,'reason':str(body['reason'])[:500],
            'changes':change_summaries,'duplicate':False}
    _store_request_and_lines(conn,tenant,actor,body,view,request_id,digest,result,changes)
    if mode=='cancel' or fully_reversed:
        _exec(conn,"UPDATE transfer_logs SET status=? WHERE id=?",('ملغاة/مرتجعة بمستند تصحيح '+result['document_number'],int(source['id'])))
    from control_services import write_audit_event
    write_audit_event(conn,'document_correction_applied',int(actor['id']),view['branch_id'],'transfer',source['id'],
        {'reason_code':'transfer_'+mode,'source_transaction_uuid':request_id},event_uuid=request_id)
    return result


def _store_request_and_lines(conn,tenant,actor,body,view,request_id,digest,result,lines):
    _exec(conn,"INSERT INTO sherif_document_correction_requests(tenant_id,request_uuid,branch_id,source_kind,source_id,actor_id,payload_hash,status,result_json,credit_uuid,amount) VALUES(?,?,?,?,?,?,?,'applied',?,?,?)",
        (tenant,request_id,int(view['branch_id']),str(view['kind']),int(view['source_id']),int(actor['id']),digest,
         json.dumps(result,ensure_ascii=False,separators=(',',':')),result.get('credit_uuid'),result.get('amount')))
    for key,item_id,qty,amount,tracked,movements,target_avg in lines:
        _exec(conn,'INSERT INTO sherif_document_correction_lines(tenant_id,request_uuid,line_key,item_id,quantity,amount,tracked_quantity,batch_movements,target_avg_cost_before) VALUES(?,?,?,?,?,?,?,?,?)',
            (tenant,request_id,str(key),int(item_id),str(qty),str(amount),str(tracked),json.dumps(movements or [],separators=(',',':')),target_avg))


def cancel_pending(conn,tenant_id,actor,body):
    ensure_schema(conn)
    try: request_id=str(uuid.UUID(str(body.get('transaction_uuid'))))
    except (ValueError,TypeError,AttributeError): raise CorrectionError('Invalid correction request identity') from None
    digest=_digest(body)
    _exec(conn,'SELECT pg_advisory_xact_lock(hashtext(?))',(str(tenant_id)+':doc-correction:'+request_id,))
    prior=_exec(conn,'SELECT payload_hash,status,result_json FROM sherif_document_correction_requests WHERE tenant_id=? AND request_uuid=? FOR UPDATE',(tenant_id,request_id)).fetchone()
    if prior:
        if prior[0].strip()!=digest: raise CorrectionError('Correction identity reused with different content')
        if prior[1]=='applied': raise CorrectionError('Correction was already applied')
        result=_json(prior[2]);result['duplicate']=True;return result
    branch=int(body.get('branch_id') or 0)
    if branch!=int(actor['branch_id']) or int(body.get('actor_id') or 0)!=int(actor['id']):raise PermissionError('Correction actor or branch mismatch')
    if actor.get('role') not in ('Super_Admin','Admin','Manager'):raise PermissionError('Manager approval required')
    if body.get('stock_verified') is not True or not str(body.get('reason') or '').strip():raise CorrectionError('Stock verification and a reason are required')
    kind=str(body.get('kind') or '')
    if kind not in ('sale','transfer'):raise CorrectionError('Invalid cancelled document kind')
    source_number=str(body.get('source_number') or '')[:120]
    result={'transaction_uuid':request_id,'payload_hash':digest,'cancelled':True,'received':True,'duplicate':False,
            'kind':kind,'source_number':source_number,'reason':str(body.get('reason') or '')[:500]}
    try:source_id=int(source_number)
    except (ValueError,TypeError):source_id=0
    view={'branch_id':branch,'kind':kind,'source_id':source_id}
    _exec(conn,"INSERT INTO sherif_document_correction_requests(tenant_id,request_uuid,branch_id,source_kind,source_id,actor_id,payload_hash,status,result_json) VALUES(?,?,?,?,?,?,?,'cancelled',?)",
        (tenant_id,request_id,branch,view['kind'],view['source_id'],int(actor['id']),digest,json.dumps(result,separators=(',',':'))))
    from control_services import write_audit_event
    write_audit_event(conn,'document_correction_cancelled',int(actor['id']),branch,kind,source_number or source_id,
        {'reason_code':'pending_request_cancelled','source_transaction_uuid':request_id},event_uuid=request_id)
    return result

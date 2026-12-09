"""Import server-proven credit notes once; never enqueue them as new sales."""
import json,hashlib,uuid
from decimal import Decimal

def apply_page(conn,data,device_id,branch_id,generation):
    if data.get('device_id')!=device_id or data.get('branch_id')!=int(branch_id) or str(data.get('generation') or '')!=str(generation or ''):raise ValueError('إيصالات الإلغاء خارج الجهاز أو الفرع أو الجيل')
    records=data.get('records')
    if not isinstance(records,list) or len(records)>200:raise ValueError('صفحة إلغاء غير صالحة')
    deferred=0;applied=0
    for record in records:
        marker='device_invoice_exclusion:'+str(branch_id)+':'+record['offline_uuid']+':'+str(record.get('credit_uuid') or '')
        legacy_marker='device_invoice_exclusion:'+str(branch_id)+':'+record['offline_uuid']
        if conn.execute('SELECT 1 FROM local_meta WHERE key IN (?,?)',(marker,legacy_marker)).fetchone():continue
        credit=record['credit'];details=json.loads(credit['notes'] or '{}') if isinstance(credit['notes'],str) else credit['notes']
        credit_amount=Decimal(str(credit['total_amount']));original_amount=Decimal(str(record['original_total']))
        if (credit['branch_id']!=int(branch_id) or credit['source_device_id']!=device_id or not details.get('_administrative_reversal')
                or details.get('reversal_of_uuid')!=record['offline_uuid'] or details.get('correction_uuid')!=record.get('correction_uuid')
                or credit_amount>=0 or original_amount<=0 or abs(credit_amount)>original_amount):raise ValueError('مستند عكسي لا يطابق الفاتورة الأصلية')
        original=conn.execute('SELECT * FROM invoices WHERE offline_uuid=?',(record['offline_uuid'],)).fetchone()
        if original:
            if (int(original['branch_id'])!=int(branch_id) or original['invoice_number']!=record['invoice_number']
                    or Decimal(str(original['total_amount']))!=Decimal(str(record['original_total']))):raise ValueError('النسخة المحلية لا تطابق إيصال الإلغاء؛ لم تُحذف')
            conn.execute('SAVEPOINT device_credit_receipt')
            # Let the existing original shift receipt retry finish BEFORE adding
            # a new credit UUID to the local closed shift's invoice membership.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='local_shift_uploads'").fetchone():
                unsent=conn.execute('SELECT 1 FROM shift_closures s LEFT JOIN local_shift_uploads u ON u.branch_id=s.branch_id AND u.shift_date=s.shift_date AND u.shift_number=s.shift_number WHERE s.branch_id=? AND u.synced_at IS NULL LIMIT 1',(branch_id,)).fetchone()
                if unsent:
                    conn.execute('ROLLBACK TO device_credit_receipt');conn.execute('RELEASE device_credit_receipt');deferred+=1;continue
            customer=record.get('customer_current')
            if customer:
                if _pending_customer_work(conn):
                    conn.execute('ROLLBACK TO device_credit_receipt');conn.execute('RELEASE device_credit_receipt');deferred+=1;continue
                _cache_customer(conn,customer)
            previous=conn.execute('SELECT * FROM invoices WHERE offline_uuid=?',(record['credit_uuid'],)).fetchone()
            remote_item_ids=[int(line.get('id') or 0) for line in details.get('items',[])]
            if previous:
                if previous['invoice_number']!=credit['invoice_number'] or Decimal(str(previous['total_amount']))!=Decimal(str(credit['total_amount'])):raise ValueError('هوية المستند العكسي مستخدمة بمحتوى مختلف')
            else:
                # Keep remote identities for the stock mirror; store only mapped local IDs on the invoice.
                remote_item_ids=[]
                local_details=json.loads(json.dumps(details,ensure_ascii=False))
                missing_mapping=False
                for item in local_details.get('items',[]):
                    remote_id=int(item.get('id') or 0); remote_item_ids.append(remote_id)
                    if remote_id==99999: continue
                    mapping=conn.execute("SELECT local_id FROM erp_id_map WHERE table_name='items' AND remote_id=?",(remote_id,)).fetchone()
                    if mapping: item['id']=mapping[0]
                    else:
                        code=str(item.get('code') or '').strip()
                        matches=conn.execute('SELECT id FROM items WHERE branch_id=? AND item_code=? ORDER BY id LIMIT 2',(branch_id,code)).fetchall() if code else []
                        if len(matches)!=1:
                            missing_mapping=True;break
                        item['id']=int(matches[0][0])
                if missing_mapping:
                    conn.execute('ROLLBACK TO device_credit_receipt');conn.execute('RELEASE device_credit_receipt');deferred+=1;continue
                conn.execute('''INSERT INTO invoices(branch_id,user_id,customer_name,customer_phone,total_amount,payment_method,notes,shift_status,created_at,sold_at,offline_uuid,sync_status,remote_invoice_id,source_device_id,invoice_number,shift_uuid)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,'synced',?,?,?,?)''',(branch_id,credit['user_id'],credit.get('customer_name') or '',credit.get('customer_phone') or '',float(credit['total_amount']),credit['payment_method'],json.dumps(local_details,ensure_ascii=False),credit['shift_status'],str(credit['created_at']),str(credit.get('sold_at') or credit['created_at']),record['credit_uuid'],record['credit_invoice_id'],device_id,credit['invoice_number'],credit.get('shift_uuid')))
            effect_marker='document_correction_effect:'+str(record['correction_uuid'])
            if not conn.execute('SELECT 1 FROM local_meta WHERE key=?',(effect_marker,)).fetchone():
                if not _apply_local_credit_effects(conn,record,credit,details,branch_id,remote_item_ids):
                    conn.execute('ROLLBACK TO device_credit_receipt');conn.execute('RELEASE device_credit_receipt');deferred+=1;continue
                conn.execute('INSERT OR REPLACE INTO local_meta(key,value) VALUES(?,?)',(effect_marker,str(record['credit_uuid'])))
            conn.execute("UPDATE invoices SET sync_status='synced',remote_invoice_id=?,shift_status='Z_Closed' WHERE offline_uuid=?",(record['invoice_id'],record['offline_uuid']))
        # If the old branch is archived/freshly enrolled, keep this history as
        # read-only evidence. Never insert an isolated negative invoice without
        # its local positive original or import another branch's transactions.
        conn.execute('INSERT OR REPLACE INTO local_meta(key,value) VALUES(?,?)',(marker,json.dumps(record,ensure_ascii=False,sort_keys=True)))
        if original:conn.execute('RELEASE device_credit_receipt')
        applied+=1
    return {'applied':applied,'deferred':deferred}


def _apply_local_credit_effects(conn,record,credit,details,branch_id,remote_item_ids):
    """Mirror the server-approved delta locally in the receipt transaction; never enqueue it again."""
    from decimal import Decimal
    correction_id=str(record['correction_uuid']);item_plan=[]
    for line_index,line in enumerate(details.get('items',[])):
        remote_id=int(remote_item_ids[line_index] if remote_item_ids and line_index<len(remote_item_ids) else line.get('id') or 0)
        if remote_id==99999:continue
        quantity=-Decimal(str(line.get('qty') or 0))
        if quantity<=0:raise ValueError('مقدار صنف المرتجع غير صالح')
        mapping=conn.execute("SELECT local_id FROM erp_id_map WHERE table_name='items' AND remote_id=?",(remote_id,)).fetchone()
        local_id=int(mapping[0]) if mapping else None
        if local_id is None:
            code=str(line.get('code') or '').strip()
            matches=conn.execute('SELECT id FROM items WHERE branch_id=? AND item_code=? ORDER BY id LIMIT 2',(branch_id,code)).fetchall() if code else []
            if len(matches)!=1:return False
            local_id=int(matches[0][0])
        item=conn.execute('SELECT id,item_name,quantity,avg_cost FROM items WHERE id=? AND branch_id=?',(local_id,branch_id)).fetchone()
        if not item:return False
        item_plan.append((remote_id,item,quantity,line))
    treasury_id=None;refund=Decimal(str(details.get('refund_amount') or -credit['total_amount']))
    if 'آجل' not in str(credit.get('payment_method') or ''):
        remote_treasury=details.get('refund_treasury_id');name=str(details.get('refund_treasury_name') or '')
        mapping=conn.execute("SELECT local_id FROM erp_id_map WHERE table_name='treasuries' AND remote_id=?",(remote_treasury,)).fetchone() if remote_treasury else None
        treasury_id=int(mapping[0]) if mapping else None
        treasury_type=str(details.get('refund_treasury_type') or 'branch')
        if treasury_id is None and name:
            if treasury_type=='company':
                rows=conn.execute("SELECT id FROM treasuries WHERE treasury_type='company' AND treasury_name=? AND is_active=1 ORDER BY id LIMIT 2",(name,)).fetchall()
            else:
                rows=conn.execute("SELECT id FROM treasuries WHERE branch_id=? AND treasury_name=? AND is_active=1 ORDER BY id LIMIT 2",(branch_id,name)).fetchall()
            if len(rows)==1:treasury_id=int(rows[0][0])
        if treasury_id is None:return False
    for remote_id,item,quantity,line in item_plan:
        conn.execute('UPDATE items SET quantity=COALESCE(quantity,0)+? WHERE id=? AND branch_id=?',(float(quantity),int(item['id']),branch_id))
        conn.execute("INSERT INTO stock_adjustments(branch_id,item_id,item_name,quantity,adjustment_type,loss_or_gain_value,notes) VALUES(?,?,?,?,?,?,?)",
            (branch_id,int(item['id']),item['item_name'],float(quantity),'مرتجع معتمد من السيرفر',0,'correction:'+correction_id))
        expiry=line.get('expiry_date')
        if expiry:
            cost=line.get('unit_cost')
            if cost is None:cost=float(item['avg_cost'] or 0)
            conn.execute("INSERT INTO inventory_batches(item_id,branch_id,quantity,remaining_quantity,expiry_date,unit_cost,source_type) VALUES(?,?,?,?,?,?,?)",
                (int(item['id']),branch_id,float(quantity),float(quantity),str(expiry),float(cost),'document_correction'))
        mapping=conn.execute("SELECT 1 FROM erp_id_map WHERE table_name='items' AND local_id=? AND remote_id=?",(int(item['id']),remote_id)).fetchone()
        if not mapping:conn.execute("INSERT OR IGNORE INTO erp_id_map(table_name,local_id,remote_id) VALUES('items',?,?)",(int(item['id']),remote_id))
    if treasury_id is not None:
        if not conn.execute("SELECT 1 FROM treasury_movements WHERE source_type='document_correction' AND source_ref=? LIMIT 1",('correction:'+correction_id,)).fetchone():
            user_map=conn.execute("SELECT local_id FROM erp_id_map WHERE table_name='users' AND remote_id=?",(credit.get('user_id'),)).fetchone()
            conn.execute("INSERT INTO treasury_movements(treasury_id,movement_type,amount,voucher_no,description,user_id,branch_id,payment_method,movement_date,source_type,source_ref) VALUES(?,?,?,?,?,?,?,?,CURRENT_DATE,'document_correction',?)",
                (treasury_id,'رد مبيعات',-float(refund),credit.get('invoice_number'),
                 'مرتجع معتمد للفاتورة '+str(record.get('invoice_number') or ''),int(user_map[0]) if user_map else None,
                 branch_id,credit.get('payment_method'),'correction:'+correction_id))
    return True

def sync_cancellations():
    import offline_store,branch_auth
    from urllib.request import Request,urlopen
    info=branch_auth.local_device_info()
    if info.get('device_active')!='1':return {'state':'not_registered','applied':0}
    branch=int(info['bound_branch_id']);identity=info['bound_device_id']
    with offline_store._SYNC_LOCK:
        conn=offline_store.get_local_connection(queue_writes=False)
        try:
            _flush_acks(conn,branch_auth,info)
            generation=dict(conn.execute("SELECT key,value FROM local_meta WHERE key='sync_generation'")).get('sync_generation','')
            key='device_history_cursor:'+str(branch)+':'+generation
            saved=conn.execute('SELECT value FROM local_meta WHERE key=?',(key,)).fetchone();after=int(saved[0]) if saved else 0
            url=branch_auth._api_url()+'/device-history/cancellations?after='+str(after)
            try:
                with urlopen(Request(url,headers=branch_auth.device_auth_headers()),timeout=12) as response:data=json.load(response)
            except __import__('urllib.error',fromlist=['HTTPError']).HTTPError as error:
                if error.code==404:return {'state':'server_upgrade_required','applied':0}
                raise
            conn.execute('BEGIN IMMEDIATE')
            current=dict(conn.execute("SELECT key,value FROM local_meta WHERE key IN ('bound_device_id','bound_branch_id','sync_generation')"))
            if current.get('bound_device_id')!=identity or str(current.get('bound_branch_id'))!=str(branch) or str(current.get('sync_generation') or '')!=generation:raise ValueError('تغير نطاق الجهاز أثناء وصول الإيصال')
            result=apply_page(conn,data,identity,branch,generation)
            if not result['deferred']:
                conn.execute('INSERT OR REPLACE INTO local_meta(key,value) VALUES(?,?)',(key,str(data['next_after'])))
                if data['records']:
                    ids=sorted(int(r['credit_invoice_id']) for r in data['records'])
                    request_id=str(uuid.uuid5(uuid.NAMESPACE_URL,'device-cancellation-ack:'+identity+':'+str(branch)+':'+generation+':'+','.join(map(str,ids))))
                    ack=dict(request_id=request_id,branch_id=branch,generation=generation,credit_ids=ids)
                    conn.execute('INSERT OR REPLACE INTO local_meta(key,value) VALUES(?,?)',('history_cancellation_ack:'+request_id,json.dumps(ack)))
            conn.commit();_flush_acks(conn,branch_auth,info)
            return dict(result,state='waiting_for_shift_ack' if result['deferred'] else 'applied')
        except Exception:conn.rollback();raise
        finally:conn.close()


def _flush_acks(conn,branch_auth,info):
    from urllib.request import Request,urlopen
    rows=conn.execute("SELECT key,value FROM local_meta WHERE key LIKE 'history_cancellation_ack:%' ORDER BY key LIMIT 5").fetchall()
    for key,value in rows:
        body=json.loads(value)
        if body['branch_id']!=int(info['bound_branch_id']):continue
        headers=branch_auth.device_auth_headers();headers['Content-Type']='application/json'
        with urlopen(Request(branch_auth._api_url()+'/device-history/received',data=json.dumps(body).encode(),headers=headers),timeout=10) as response:reply=json.load(response)
        if reply.get('request_id')!=body['request_id'] or reply.get('received') is not True or reply.get('credit_ids')!=body['credit_ids']:raise ValueError('إيصال استلام تسوية غير مطابق')
        conn.execute('DELETE FROM local_meta WHERE key=? AND value=?',(key,value));conn.commit()


def _pending_customer_work(conn):
    import re
    for row in conn.execute("SELECT sql_text FROM sync_queue WHERE COALESCE(sync_status,'pending') NOT IN ('synced','ignored','cancelled_reset')"):
        if re.search(r'\bcustomers\b',row[0] or '',re.I):return True
    for row in conn.execute("SELECT payload_json FROM erp_outbox WHERE COALESCE(sync_status,'pending') NOT IN ('synced','ignored','cancelled_reset')"):
        try:
            value=json.loads(row[0]);events=value.get('events',[]) if isinstance(value,dict) else value
            if any(event.get('table')=='customers' for event in events):return True
        except (TypeError,ValueError,AttributeError):return True
    return False

def _cache_customer(conn,customer):
    for field in ('balance','total_purchases'):
        if not Decimal(str(customer[field])).is_finite():raise ValueError('رصيد عميل غير صالح')
    rows=conn.execute('SELECT id FROM customers WHERE phone=?',(customer['phone'],)).fetchall()
    if len(rows)>1:raise ValueError('حساب العميل المحلي غير وحيد؛ لم يُستبدل أي رصيد')
    if rows:local_id=rows[0][0]
    else:
        local_id=int(customer['id'])
        if conn.execute('SELECT 1 FROM customers WHERE id=?',(local_id,)).fetchone():local_id=int(conn.execute('SELECT COALESCE(MAX(id),0)+1 FROM customers').fetchone()[0])
    mapping=conn.execute("SELECT remote_id FROM erp_id_map WHERE table_name='customers' AND local_id=?",(local_id,)).fetchone()
    if mapping and int(mapping[0])!=int(customer['id']):raise ValueError('خريطة هوية العميل متعارضة؛ لم يتغير رصيده')
    conn.execute('INSERT INTO customers(id,customer_name,phone,balance,total_purchases) VALUES(?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET customer_name=excluded.customer_name,phone=excluded.phone,balance=excluded.balance,total_purchases=excluded.total_purchases',(local_id,customer['customer_name'],customer['phone'],float(customer['balance']),float(customer['total_purchases'])))
    conn.execute("INSERT INTO erp_id_map(table_name,local_id,remote_id) VALUES('customers',?,?) ON CONFLICT(table_name,local_id) DO UPDATE SET remote_id=excluded.remote_id",(local_id,int(customer['id'])))

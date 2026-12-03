"""Per-company customizable display labels with an idempotent offline outbox."""
import hashlib,json,threading,uuid
from datetime import datetime,timezone

DEFAULTS={
 'group.inventory':'📦 المخازن والأصناف','group.production':'🏭 التحميص والتصنيع','group.parties':'👥 جهات التعامل والحسابات','group.finance':'💰 المالية والإيصالات','group.reports':'🏦 الخزينة وجميع التقارير',
 'item.production':'🥜 التحميص والخلط','item.production_mix':'1- خلط','item.production_roast':'2- تحميص','item.production_log':'3- سجل الإنتاج',
 'item.sale':'1- فاتورة بيع','item.sale_archive':'2- الأرشيف وإعادة الطباعة','item.purchase':'1- فاتورة مشتريات','item.purchase_archive':'2- أرشيف وتقارير المشتريات',
 'item.inventory':'1- الأصناف وتعديل الكميات والأسعار','item.inventory_new':'2- إضافة صنف جديد','item.item_import':'6- استيراد الأصناف من Excel'
}
_LOCK=threading.Lock();_SYNCING=False;_LAST_SYNC=0.0

def _raw(conn):return getattr(conn,'_conn',conn)
def _ensure(conn):
 conn.execute('CREATE TABLE IF NOT EXISTS sherif_label_outbox(event_id TEXT PRIMARY KEY, payload_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT \'pending\', created_at TEXT NOT NULL)')
 conn.execute('CREATE TABLE IF NOT EXISTS sherif_label_meta(meta_key TEXT PRIMARY KEY,meta_value TEXT NOT NULL)')

def _label_key(kind,text):return kind+':'+hashlib.sha256(str(text).encode('utf-8')).hexdigest()[:20]
def menu_label_defaults(groups):
 values={}
 for group,items in groups.items():
  values[_label_key('group',group)]=group
  for _,label,_ in items:values.setdefault(_label_key('item',label),label)
 return values

def _read_labels_from(conn):
 _ensure(conn);rows=conn.execute("SELECT setting_key,setting_value FROM app_settings WHERE setting_key LIKE 'sherif_label:%'").fetchall()
 return {str(r[0])[13:]:str(r[1]) for r in rows}

def read_local_labels():
 from offline_store import get_local_connection
 c=get_local_connection(queue_writes=False)
 try:return _read_labels_from(c)
 finally:c.close()

def apply_menu_labels(groups,overrides=None):
 overrides=overrides if overrides is not None else read_local_labels();out={}
 for group,items in groups.items():
  shown_group=overrides.get(_label_key('group',group),group)
  out[shown_group]=[(target,overrides.get(_label_key('item',label),label),state) for target,label,state in items]
 return out

def save_local_labels(changes,actor_id):
 if not isinstance(changes,dict) or len(changes)>500:raise ValueError('قائمة المسميات غير صالحة.')
 from offline_store import get_local_connection
 c=get_local_connection(queue_writes=False);raw=_raw(c)
 try:
  row=c.execute('SELECT role,is_active FROM users WHERE id=?',(int(actor_id),)).fetchone()
  if not row or not row[1] or row[0] not in ('Super_Admin','Admin'):raise PermissionError('صلاحية مدير مطلوبة.')
  clean={}
  # UI keys must be generated from trusted defaults supplied in the request.
  for key,value in changes.items():
   if not isinstance(key,str) or not key.startswith(('group:','item:')) or not isinstance(value,str) or not 1<=len(value.strip())<=100:raise ValueError('اسم المسّمى غير صالح.')
   clean[key]=value.strip()
  event=str(uuid.uuid4());stamp=datetime.now(timezone.utc).isoformat(timespec='seconds')
  raw.execute('BEGIN IMMEDIATE');_ensure(raw)
  for key,value in clean.items():c.execute('INSERT INTO app_settings(setting_key,setting_value,updated_at) VALUES(?,?,?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value,updated_at=excluded.updated_at',('sherif_label:'+key,value,stamp))
  payload={'event_id':event,'expected_revision':int((c.execute("SELECT meta_value FROM sherif_label_meta WHERE meta_key='revision'").fetchone() or [0])[0]),'labels':_read_labels_from(c)}
  c.execute('INSERT INTO sherif_label_outbox(event_id,payload_json,status,created_at) VALUES(?,?,?,?)',(event,json.dumps(payload,ensure_ascii=False,sort_keys=True),'pending',stamp))
  c.commit()
  request_sync()
  return event
 except Exception:
  raw.rollback();raise
 finally:c.close()

def _apply_remote(labels,revision):
 from offline_store import get_local_connection
 c=get_local_connection(queue_writes=False);raw=_raw(c)
 try:
  raw.execute('BEGIN IMMEDIATE');_ensure(raw)
  pending=c.execute("SELECT 1 FROM sherif_label_outbox WHERE status='pending' LIMIT 1").fetchone()
  if not pending:
   stamp=datetime.now(timezone.utc).isoformat(timespec='seconds')
   for key,value in labels.items():
    if isinstance(key,str) and key.startswith(('group:','item:')) and isinstance(value,str) and len(value)<=100:
     c.execute('INSERT INTO app_settings(setting_key,setting_value,updated_at) VALUES(?,?,?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value,updated_at=excluded.updated_at',('sherif_label:'+key,value,stamp))
   c.execute("INSERT INTO sherif_label_meta(meta_key,meta_value) VALUES('revision',?) ON CONFLICT(meta_key) DO UPDATE SET meta_value=excluded.meta_value",(str(int(revision)),))
  c.commit()
 finally:c.close()

def _sync_worker():
 global _SYNCING,_LAST_SYNC
 try:
  from sherif_network import server_enabled
  if not server_enabled():return
  from offline_store import get_local_connection,_request_with_auth_retry
  c=get_local_connection(queue_writes=False)
  try:
   _ensure(c);row=c.execute("SELECT event_id,payload_json FROM sherif_label_outbox WHERE status='pending' ORDER BY created_at LIMIT 1").fetchone()
  finally:c.close()
  if row:
   event,payload=row[0],json.loads(row[1])
   for attempt in range(2):
    response=_request_with_auth_retry('POST','/admin/program-labels',json=payload,timeout=8)
    if response.status_code==409 and attempt==0:
     remote=_request_with_auth_retry('GET','/sync/program-labels',timeout=8);remote.raise_for_status();snap=remote.json()
     payload['expected_revision']=int(snap.get('revision') or 0)
     continue
    response.raise_for_status();body=response.json();break
   from offline_store import get_local_connection
   c=get_local_connection(queue_writes=False)
   try:
    _ensure(c);c.execute("UPDATE sherif_label_outbox SET status='sent' WHERE event_id=?",(event,));c.execute("INSERT INTO sherif_label_meta(meta_key,meta_value) VALUES('revision',?) ON CONFLICT(meta_key) DO UPDATE SET meta_value=excluded.meta_value",(str(int(body.get('revision') or 0)),));c.commit()
   finally:c.close()
  remote=_request_with_auth_retry('GET','/sync/program-labels',timeout=8);remote.raise_for_status();snap=remote.json();_apply_remote(snap.get('labels') or {},snap.get('revision') or 0)
 except Exception:
  import logging;logging.getLogger(__name__).exception('Program label sync failed; local labels retained')
 finally:
  with _LOCK:_SYNCING=False

def request_sync():
 global _SYNCING,_LAST_SYNC
 import time
 from sherif_network import server_enabled
 if not server_enabled():return False
 with _LOCK:
  if _SYNCING or time.monotonic()-_LAST_SYNC<20:return False
  _SYNCING=True;_LAST_SYNC=time.monotonic()
 threading.Thread(target=_sync_worker,name='sherif-label-sync',daemon=True).start();return True


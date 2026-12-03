"""Offline-verifiable, device-bound SHERIF licenses.

The private signing key is owned by the issuer and never belongs in client builds.
Existing installations remain grandfathered unless they explicitly carry a license.
"""
from __future__ import annotations
import base64, hashlib, json, os, re, uuid
from datetime import datetime, timezone
from pathlib import Path

LICENSE_PUBLIC_KEY_B64 = 'KmlrzIG1XIMMxkupreJq82/6/3X6AiLgWGCGXXZrWK4='
PRODUCT = 'SHERIF-POS'
SCHEMA = 1

class LicenseError(ValueError):
    pass

def _canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')

def _decode_b64(value):
    try: return base64.urlsafe_b64decode(str(value) + '=' * (-len(str(value)) % 4))
    except Exception: raise LicenseError('ملف الترخيص غير صالح.') from None

def device_fingerprint(system_values=None):
    """Hash stable machine identifiers; never includes install or data paths."""
    values = system_values
    if values is None:
        values = {}
        if os.name == 'nt':
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'SOFTWARE\Microsoft\Cryptography') as key:
                    values['machine_guid'] = winreg.QueryValueEx(key, 'MachineGuid')[0]
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DESCRIPTION\System\BIOS') as key:
                    for target, name in (('system_uuid','SystemUUID'),('baseboard_serial','BaseBoardSerialNumber')):
                        try: values[target] = winreg.QueryValueEx(key, name)[0]
                        except OSError: pass
            except OSError:
                pass
        else:
            for name, path in (('machine_id','/etc/machine-id'),('system_uuid','/sys/class/dmi/id/product_uuid')):
                try: values[name] = Path(path).read_text(encoding='utf-8').strip()
                except OSError: pass
    normalized = {str(k): re.sub(r'\s+', ' ', str(v)).strip().casefold()
                  for k,v in dict(values or {}).items() if str(v or '').strip()}
    if not normalized:
        raise LicenseError('تعذر قراءة هوية الجهاز.')
    material = _canonical({'product':PRODUCT,'ids':normalized})
    return hashlib.sha256(material).hexdigest()

def verify_document(document, expected_fingerprint=None, company=None, now=None):
    """Validate issuer signature, product, device, dates, and optional company."""
    try:
        doc = json.loads(document) if isinstance(document,(bytes,str)) else document
        payload = doc['payload']; signature = _decode_b64(doc['signature'])
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        pub = base64.b64decode(LICENSE_PUBLIC_KEY_B64, validate=True)
        Ed25519PublicKey.from_public_bytes(pub).verify(signature, _canonical(payload))
        if payload.get('schema') != SCHEMA or payload.get('product') != PRODUCT: raise LicenseError('نوع الترخيص غير مدعوم.')
        lid = str(uuid.UUID(str(payload.get('license_id'))))
        fp = str(payload.get('device_fingerprint') or '')
        if not re.fullmatch(r'[0-9a-f]{64}', fp): raise LicenseError('بصمة الترخيص غير صالحة.')
        if expected_fingerprint is not None and not __import__('hmac').compare_digest(fp, str(expected_fingerprint)):
            raise LicenseError('هذا الترخيص غير مخصص لهذا الجهاز.')
        name = str(payload.get('company') or '').strip()
        if not name or len(name)>120: raise LicenseError('اسم المنشأة في الترخيص غير صالح.')
        if company is not None and name.casefold()!=str(company).strip().casefold(): raise LicenseError('اسم المنشأة لا يطابق الترخيص.')
        issued = datetime.fromisoformat(str(payload['issued_at']).replace('Z','+00:00'))
        expires = payload.get('expires_at')
        now = now or datetime.now(timezone.utc)
        if issued.tzinfo is None or issued > now.replace(microsecond=0): raise LicenseError('تاريخ الترخيص غير صالح.')
        grace_days=payload.get('grace_days',30)
        if type(grace_days) is not int or not 0<=grace_days<=90:raise LicenseError('مهلة الترخيص غير صالحة.')
        in_grace=False
        if expires:
            exp = datetime.fromisoformat(str(expires).replace('Z','+00:00'))
            if exp.tzinfo is None:raise LicenseError('تاريخ انتهاء الترخيص غير صالح.')
            in_grace=now>exp
            if in_grace and now>exp+__import__('datetime').timedelta(days=grace_days): raise LicenseError('انتهت صلاحية الترخيص ومهلة السماح.')
        return {'license_id':lid,'company':name,'device_fingerprint':fp,'issued_at':issued.isoformat(),'expires_at':expires,'grace_days':grace_days,'in_grace':in_grace,'features':payload.get('features',[])}
    except LicenseError: raise
    except Exception: raise LicenseError('تعذر التحقق من توقيع الترخيص.') from None

def license_path():
    from sherif_paths import data_dir
    return data_dir() / 'sherif_license.json'

def save_license(document, company=None):
    info=verify_document(document, device_fingerprint(), company)
    path=license_path(); path.parent.mkdir(parents=True,exist_ok=True)
    raw=_canonical(document if isinstance(document,dict) else json.loads(document))
    tmp=path.with_suffix(path.suffix+'.pending')
    with tmp.open('xb') as f: f.write(raw); f.flush(); os.fsync(f.fileno())
    os.replace(tmp,path)
    return info

def read_license(now=None):
    path=license_path()
    if not path.is_file(): return None
    try: return verify_document(path.read_bytes(),device_fingerprint(),now=now)
    except OSError: return None

def existing_install_is_grandfathered(conn):
    """Avoid lockout during migration; only a previously completed local setup qualifies."""
    try:
        row=conn.execute("SELECT value FROM local_meta WHERE key='setup_complete'").fetchone()
        return bool(row and str(row[0])=='1')
    except Exception: return False

def verify_owner_operator_token(document, tenant_id, now=None):
    """Validate short-lived owner authority for the revocation upload endpoint."""
    try:
        doc=json.loads(document) if isinstance(document,(bytes,str)) else document
        payload=doc['payload']
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        Ed25519PublicKey.from_public_bytes(base64.b64decode(LICENSE_PUBLIC_KEY_B64,validate=True)).verify(_decode_b64(doc['signature']),_canonical(payload))
        now=now or datetime.now(timezone.utc)
        if payload.get('schema')!=SCHEMA or payload.get('product')!=PRODUCT or payload.get('purpose')!='sherif-license-operator':raise LicenseError('نوع تفويض المالك غير مدعوم.')
        if str(uuid.UUID(str(payload.get('tenant_id'))))!=str(uuid.UUID(str(tenant_id))):raise LicenseError('صلاحية المالك غير مطابقة للمنشأة.')
        issued=datetime.fromisoformat(str(payload['issued_at']).replace('Z','+00:00'))
        exp=datetime.fromisoformat(str(payload['expires_at']).replace('Z','+00:00'))
        if issued.tzinfo is None or exp.tzinfo is None or issued>now.replace(microsecond=0) or exp<=issued or exp-issued>__import__('datetime').timedelta(hours=24):raise LicenseError('مدة تفويض المالك غير صالحة.')
        if now>exp:raise LicenseError('انتهت صلاحية تفويض المالك.')
        if not re.fullmatch(r'[0-9a-f]{32}',str(payload.get('nonce') or '')):raise LicenseError('معرّف تفويض المالك غير صالح.')
        return True
    except LicenseError:raise
    except Exception:raise LicenseError('تعذر التحقق من تفويض المالك.') from None

def verify_revocation_bundle(document, now=None, grace_days=30):
    """Verify owner-signed revocation state; callers cache it only through its expiry."""
    try:
        doc=json.loads(document) if isinstance(document,(bytes,str)) else document
        payload=doc['payload']; sig=_decode_b64(doc['signature'])
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        Ed25519PublicKey.from_public_bytes(base64.b64decode(LICENSE_PUBLIC_KEY_B64,validate=True)).verify(sig,_canonical(payload))
        if payload.get('product')!=PRODUCT or payload.get('schema')!=SCHEMA: raise LicenseError('قائمة الإلغاء غير مدعومة.')
        checked=datetime.fromisoformat(str(payload['generated_at']).replace('Z','+00:00'))
        expiry=datetime.fromisoformat(str(payload['expires_at']).replace('Z','+00:00'))
        now=now or datetime.now(timezone.utc)
        if checked.tzinfo is None or expiry.tzinfo is None or checked>now: raise LicenseError('تاريخ قائمة الإلغاء غير صالح.')
        if now>expiry and (now-expiry).total_seconds()>grace_days*86400: raise LicenseError('انتهت مهلة التحقق من الترخيص.')
        ids=payload.get('revoked_license_ids',[])
        if not isinstance(ids,list) or len(ids)>100000: raise LicenseError('قائمة الإلغاء غير صالحة.')
        return {'revoked_license_ids':{str(uuid.UUID(str(x))) for x in ids},'generated_at':checked,'expires_at':expiry,'stale':now>expiry}
    except LicenseError: raise
    except Exception: raise LicenseError('تعذر التحقق من قائمة إلغاء التراخيص.') from None

def license_status_from_db(conn, now=None):
    """Read the stored signed license and cached revocations without network access."""
    row=conn.execute("SELECT value FROM local_meta WHERE key='sherif_license_document'").fetchone()
    if not row:
        return {'state':'grandfathered' if existing_install_is_grandfathered(conn) else 'unlicensed'}
    try:
        doc=json.loads(row[0])
        info=verify_document(doc,device_fingerprint(),now=now)
        bundle_row=conn.execute("SELECT value FROM local_meta WHERE key='sherif_license_revocations'").fetchone()
        if bundle_row:
            state=verify_revocation_bundle(bundle_row[0],now=now)
            if info['license_id'] in state['revoked_license_ids']:
                return {'state':'revoked','license_id':info['license_id']}
            if state['stale']:
                info['stale_revocations']=True
        info['state']='grace' if info.get('in_grace') else 'valid'
        return info
    except LicenseError as exc:
        return {'state':'invalid','reason':str(exc)}

def store_revocation_bundle(conn, envelope):
    """Cache only a signed owner bundle; never changes company or transaction rows."""
    verify_revocation_bundle(envelope)
    import json
    conn.execute("INSERT OR REPLACE INTO local_meta(key,value) VALUES('sherif_license_revocations',?)",(json.dumps(envelope,ensure_ascii=False,sort_keys=True),))
    conn.commit()

def activate_license_document(conn, document, company):
    """Install a new owner-signed license for this machine without touching work data."""
    info=verify_document(document,device_fingerprint(),company)
    conn.execute("INSERT OR REPLACE INTO local_meta(key,value) VALUES('sherif_license_document',?)",(json.dumps(document,ensure_ascii=False,sort_keys=True),))
    conn.commit()
    return info

def request_revocation_sync():
    """Fetch owner-signed revocations in a daemon only when a server is configured."""
    import threading
    if os.name!='nt':return False
    from sherif_network import server_enabled
    if not server_enabled():return False
    lock=globals().setdefault('_REVOCATION_LOCK',threading.Lock())
    with lock:
        if globals().get('_REVOCATION_SYNCING'):return False
        globals()['_REVOCATION_SYNCING']=True
    def worker():
        try:
            from offline_store import get_local_connection,_request_with_auth_retry
            response=_request_with_auth_retry('GET','/license/revocations',timeout=8)
            response.raise_for_status();envelope=response.json().get('envelope')
            if envelope is None:return
            conn=get_local_connection(queue_writes=False)
            try:store_revocation_bundle(conn,envelope)
            finally:conn.close()
        except Exception:
            import logging
            logging.getLogger(__name__).exception('License revocation refresh failed; cached data retained')
        finally:
            with lock:globals()['_REVOCATION_SYNCING']=False
    threading.Thread(target=worker,name='sherif-license-check',daemon=True).start()
    return True


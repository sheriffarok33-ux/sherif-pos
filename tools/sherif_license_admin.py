r"""Owner-only SHERIF license issuer. Keep the signing key in D:\POS\_SIGNING."""
import argparse, base64, json, os, uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT=Path(__file__).resolve().parents[1]
KEY=ROOT/'_SIGNING'/'sherif_license_ed25519.pem'
REGISTRY=ROOT/'_SIGNING'/'sherif_license_registry.json'
PUBLIC_KEY_B64='KmlrzIG1XIMMxkupreJq82/6/3X6AiLgWGCGXXZrWK4='
PRODUCT='SHERIF-POS'

def canonical(value): return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode('utf-8')
def write_json(path,value):
    path=Path(path);tmp=path.with_suffix(path.suffix+'.pending')
    with tmp.open('xb') as f:f.write(canonical(value));f.flush();os.fsync(f.fileno())
    os.replace(tmp,path)
def private_key():
    if not KEY.is_file():raise SystemExit('License signing key unavailable in protected _SIGNING directory.')
    key=serialization.load_pem_private_key(KEY.read_bytes(),password=None)
    if not isinstance(key,Ed25519PrivateKey):raise SystemExit('License signing key has an unsupported algorithm.')
    expected=base64.b64decode(PUBLIC_KEY_B64,validate=True)
    actual=key.public_key().public_bytes(serialization.Encoding.Raw,serialization.PublicFormat.Raw)
    if not __import__('hmac').compare_digest(actual,expected):
        raise SystemExit('License signing key does not match the client verifier.')
    return key
def sign(payload):
    return {'payload':payload,'signature':base64.urlsafe_b64encode(private_key().sign(canonical(payload))).decode().rstrip('=')}
def registry():
    if not REGISTRY.exists():return {'schema':1,'licenses':{}}
    data=json.loads(REGISTRY.read_text(encoding='utf-8'))
    if data.get('schema')!=1 or not isinstance(data.get('licenses'),dict):raise SystemExit('License registry invalid; left unchanged.')
    return data
def issue(args):
    import re
    fp=args.fingerprint.strip().lower()
    if not re.fullmatch(r'[0-9a-f]{64}',fp):raise SystemExit('Fingerprint must be 64 lowercase hexadecimal characters.')
    company=args.company.strip()
    if not company or len(company)>120:raise SystemExit('Company name is invalid.')
    data=registry();lid=str(uuid.uuid4())
    expires=None if args.days==0 else (datetime.now(timezone.utc)+timedelta(days=args.days)).replace(microsecond=0).isoformat().replace('+00:00','Z')
    payload={'schema':1,'product':PRODUCT,'license_id':lid,'company':company,'device_fingerprint':fp,'issued_at':datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00','Z'),'expires_at':expires,'grace_days':30,'features':['pos','inventory','reports']}
    doc=sign(payload);out=Path(args.output).resolve()
    if out.exists():raise SystemExit('Output file exists; refusing to overwrite.')
    write_json(out,doc)
    data['licenses'][lid]={'company':company,'device_fingerprint':fp,'issued_at':payload['issued_at'],'expires_at':expires,'state':'active'}
    write_json(REGISTRY,data)
    print('license_id='+lid);print('license_file='+str(out));print('private_key_output=withheld')
def revoke(args):
    out=Path(args.output).resolve()
    if out.exists():raise SystemExit('Output file exists; refusing to overwrite.')
    data=registry();lid=str(uuid.UUID(args.license_id));row=data['licenses'].get(lid)
    if not row:raise SystemExit('Unknown license id.')
    row['state']='revoked';row['revoked_at']=datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace('+00:00','Z')
    write_json(REGISTRY,data)
    ids=sorted(k for k,v in data['licenses'].items() if v.get('state')=='revoked')
    now=datetime.now(timezone.utc).replace(microsecond=0)
    payload={'schema':1,'product':PRODUCT,'generated_at':now.isoformat().replace('+00:00','Z'),'expires_at':(now+timedelta(days=7)).isoformat().replace('+00:00','Z'),'revoked_license_ids':ids}
    write_json(out,sign(payload));print('revocation_bundle='+str(out));print('revoked_count='+str(len(ids)));print('private_key_output=withheld')
def operator_token(args):
    tenant=str(uuid.UUID(args.tenant_id));now=datetime.now(timezone.utc).replace(microsecond=0)
    payload={'schema':1,'product':PRODUCT,'purpose':'sherif-license-operator','tenant_id':tenant,'issued_at':now.isoformat().replace('+00:00','Z'),'expires_at':(now+timedelta(hours=args.hours)).isoformat().replace('+00:00','Z'),'nonce':uuid.uuid4().hex}
    out=Path(args.output).resolve()
    if out.exists():raise SystemExit('Output file exists; refusing to overwrite.')
    write_json(out,sign(payload));print('owner_operator_token='+str(out));print('valid_hours='+str(args.hours));print('private_key_output=withheld')

def main():
    p=argparse.ArgumentParser(prog='sherif-license-admin');sub=p.add_subparsers(required=True)
    i=sub.add_parser('issue');i.add_argument('--fingerprint',required=True);i.add_argument('--company',required=True);i.add_argument('--days',type=int,default=0);i.add_argument('--output',required=True);i.set_defaults(run=issue)
    r=sub.add_parser('revoke');r.add_argument('--license-id',required=True);r.add_argument('--output',required=True);r.set_defaults(run=revoke)
    t=sub.add_parser('operator-token');t.add_argument('--tenant-id',required=True);t.add_argument('--hours',type=int,default=1);t.add_argument('--output',required=True);t.set_defaults(run=operator_token)
    args=p.parse_args()
    if getattr(args,'days',0)<0:raise SystemExit('days cannot be negative')
    if getattr(args,'hours',1)<1 or getattr(args,'hours',1)>24:raise SystemExit('hours must be between 1 and 24')
    args.run(args)
if __name__=='__main__':main()

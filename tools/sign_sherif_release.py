"""Create signed SHERIF test/release assets; private keys remain outside the package."""
import argparse
import base64
import hashlib
import json
import re
import sys
import time
import zipfile
from pathlib import Path


def create_assets(exe, worker, key, key_id, seq, version, output, days=30, python_runtime=None, approved_worker_sha256=()):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}',key_id):raise ValueError('Invalid key identifier')
    if type(seq) is not int or seq<1 or not re.fullmatch(r'(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)',version):raise ValueError('Invalid release identity')
    if type(days) is not int or not 1<=days<=90:raise ValueError('Invalid expiration')
    if python_runtime is None:python_runtime=f'{sys.version_info.major}.{sys.version_info.minor}'
    if not isinstance(python_runtime,str) or not re.fullmatch(r'[1-9][0-9]*\.[0-9]+',python_runtime):raise ValueError('Invalid target Python runtime')
    exe,worker,output=Path(exe),Path(worker),Path(output)
    data=exe.read_bytes();worker_data=worker.read_bytes()
    if any(not isinstance(value,str) or not re.fullmatch(r'[a-f0-9]{64}',value) for value in approved_worker_sha256):
        raise ValueError('Invalid previously approved worker digest')
    if not data.startswith(b'MZ') or not worker_data.startswith(b'MZ'):raise ValueError('Expected Windows executable files')
    private=serialization.load_pem_private_key(Path(key).read_bytes(),password=None)
    if not isinstance(private,rsa.RSAPrivateKey) or not 3072<=private.key_size<=8192 or private.public_key().public_numbers().e!=65537:
        raise ValueError('Unsupported signing key')
    if not output.is_dir():raise ValueError('Output directory must exist')
    package=output/'sherif-windows.zip';envelope_path=output/'sherif-windows-envelope.json'
    if package.exists() or envelope_path.exists():raise FileExistsError('Release assets already exist')
    with zipfile.ZipFile(package,'x',compression=zipfile.ZIP_DEFLATED) as archive:archive.writestr('pos.exe',data)
    try:
        raw=package.read_bytes();now=int(time.time())
        manifest={'protocol':1,'component':'windows','release_seq':seq,'version':version,
          'requires_python':python_runtime,'platform':'win_amd64',
          'issued_at':now,'expires_at':now+days*86400,'package_size':len(raw),
          'package_sha256':hashlib.sha256(raw).hexdigest(),'audience':'all','target_device_ids':[],
          'files':[{'path':'pos.exe','size':len(data),'sha256':hashlib.sha256(data).hexdigest()}],
          'kind':'exe','database_compatibility':{'format':1,'reader_min':1,'reader_max':1,'schema_changes':False},
          'approved_worker_host_sha256':sorted({hashlib.sha256(worker_data).hexdigest(),*approved_worker_sha256})}
        payload=json.dumps(manifest,sort_keys=True,separators=(',',':')).encode()
        signature=private.sign(payload,padding.PKCS1v15(),hashes.SHA256())
        envelope={'key_id':key_id,'payload':base64.b64encode(payload).decode(),'signature':base64.b64encode(signature).decode()}
        with envelope_path.open('x',encoding='utf-8') as f:json.dump(envelope,f,separators=(',',':'))
    except BaseException:
        package.unlink(missing_ok=True)
        raise
    numbers=private.public_key().public_numbers()
    return {'public_key':{key_id:{'n':format(numbers.n,'x'),'e':numbers.e}},'sequence':seq}


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--exe',required=True);parser.add_argument('--worker',required=True)
    parser.add_argument('--key',required=True);parser.add_argument('--key-id',required=True);parser.add_argument('--seq',required=True,type=int)
    parser.add_argument('--version',required=True);parser.add_argument('--output',required=True);parser.add_argument('--days',type=int,default=30)
    parser.add_argument('--python-runtime',required=True,help='Python version embedded in the Windows executable, for example 3.13')
    parser.add_argument('--approved-worker-sha256',action='append',default=[],help='Previously approved worker host digest to preserve updater compatibility')
    a=parser.parse_args();result=create_assets(a.exe,a.worker,a.key,a.key_id,a.seq,a.version,a.output,a.days,a.python_runtime,a.approved_worker_sha256)
    print(json.dumps(result,sort_keys=True))


if __name__=='__main__':main()

"""Independent offline worker; wait for normal POS shutdown without terminating it."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import central_updater as updater


def run(root, timeout=45):
    root=Path(root).resolve()
    stage=updater.checked_path(root,'.updates/sherif')
    request=updater.read_json(stage/'request.json')
    keys=updater.read_json(root/'update_public_keys.json')
    previous=updater.verify_envelope(request['previous_envelope'],keys)
    candidate=updater.verify_envelope(request['envelope'],keys)
    if type(previous.get('release_seq')) is not int:
        raise ValueError('Signed previous release sequence is required')
    if updater.installed_pos_image_present(root,'pos.exe'):
        raise RuntimeError('SHERIF is still running; update deferred')
    device_id=None
    if candidate.get('audience') == 'devices':
        identity=updater.device_identity(root)
        if not identity or not identity.get('device_id'):
            raise ValueError('Device identity required for targeted update')
        device_id=identity['device_id']
    result=updater.install_sherif_candidate(root,stage/'candidate.zip',request['envelope'],
                                            request['previous_envelope'],{'release_seq':previous['release_seq']},
                                            device_id=device_id)
    nonce=secrets.token_hex(16)
    marker=updater.checked_path(root,'.updates/sherif/health-'+nonce+'.json')
    env=dict(os.environ,SHERIF_UPDATE_HEALTH_NONCE=nonce)
    process=None
    try:
        process=subprocess.Popen([str(root/'pos.exe')],cwd=str(root),env=env,
                                 stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        deadline=time.monotonic()+timeout
        while time.monotonic()<deadline:
            if process.poll() is not None: break
            if marker.is_file():
                health=updater.read_json(marker)
                image_hash=hashlib.sha256((root/'pos.exe').read_bytes()).hexdigest()
                if (health.get('nonce')==nonce and health.get('state')=='ready'
                    and (health.get('pid')==process.pid or health.get('parent_pid')==process.pid)
                    and image_hash==updater._sherif_exe_item(candidate)['sha256']):
                    updater.atomic_json(stage/'last-good-envelope.json',request['envelope'])
                    updater.checked_path(root,'.updates/sherif/transaction.json').unlink()
                    marker.unlink(missing_ok=True)
                    # Successful updates must not block staging the next release.
                    try:
                        (stage/'request.json').unlink(missing_ok=True)
                        (stage/'candidate.zip').unlink(missing_ok=True)
                    except OSError:
                        return {'state':'installed_cleanup_pending','release_seq':result['release_seq']}
                    return {'state':'installed','release_seq':result['release_seq']}
            time.sleep(.2)
    except Exception:
        # Recovery below is only safe after the launched image is no longer running.
        pass
    if process is not None and process.poll() is None:
        updater.atomic_json(stage/'status.json',{'state':'recovery_waiting_shutdown','release_seq':result['release_seq']})
        # Never terminate a user session: restore automatically once the image closes.
        process.wait()
    if not updater.recover_sherif_update(root):
        raise RuntimeError('Update recovery was not confirmed')
    marker.unlink(missing_ok=True)
    # Keep the signed last-good record, but permit a corrected future candidate.
    (stage/'request.json').unlink(missing_ok=True)
    (stage/'candidate.zip').unlink(missing_ok=True)
    return {'state':'rolled_back','release_seq':result['release_seq']}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',required=True)
    parser.add_argument('--timeout',type=float,default=45)
    parser.add_argument('--wait',action='store_true')
    args=parser.parse_args()
    root=Path(args.root).resolve()
    lock=updater.lock_file(updater.checked_path(root,'.updates/sherif/launcher.lock'),timeout=0)
    try:
        if args.wait:
            while updater.installed_pos_image_present(root,'pos.exe'):
                time.sleep(2)
        print(json.dumps(run(root,args.timeout),ensure_ascii=False))
    finally:
        lock.close()


if __name__=='__main__':main()

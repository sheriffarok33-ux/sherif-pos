"""Offline SHERIF update worker; invoke independently only after closing POS.

No network download and no process termination. Health is a local startup signal;
production release remains disabled until the worker and launcher are packaged/tested.
"""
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
                    and health.get('release_seq')==candidate['release_seq']
                    and health.get('version')==candidate.get('version')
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


def run_after_safe_exit(root, owner_pid, ticket, timeout=120):
    """Apply only after the guarded application exit is certified."""
    root=Path(root).resolve()
    ticket=Path(ticket).resolve()
    if (type(owner_pid) is not int or owner_pid<=0 or ticket.parent!=root/'.updates'
            or not ticket.name.startswith('exit-'+str(owner_pid)+'-') or ticket.suffix!='.json'):
        raise ValueError('Invalid safe-exit ticket')
    updater.checked_path(root,'.updates/'+ticket.name)
    # A prepared update can wait while the cashier is still working.
    # Never abandon it merely because the safe shutdown takes over two minutes.
    while not updater.wait_for_update_owner_exit(owner_pid,root,timeout):
        pass
    info=updater.read_json(ticket)
    if (info.get('pid')!=owner_pid or info.get('action')!='apply'
            or info.get('clean_exit') is not True or info.get('restart') is not True
            or set(info)!={'pid','action','clean_exit','restart'}):
        raise ValueError('Safe exit was not confirmed')
    # The WebView/server child can outlive the guarded parent briefly. Wait for
    # every installed pos.exe image before entering the replacement path.
    while updater.installed_pos_image_present(root,'pos.exe'):
        time.sleep(0.25)
    return run(root)


def recover_after_startup_exit(root, owner_pid, timeout=120):
    'Recover an interrupted signed replacement before the desktop UI starts.'
    root=Path(root).resolve()
    if type(owner_pid) is not int or owner_pid<=0:
        raise ValueError('Invalid startup recovery owner')
    if not updater.wait_for_update_owner_exit(owner_pid,root,timeout):
        return {'state':'owner_still_running'}
    deadline=time.monotonic()+30
    while updater.installed_pos_image_present(root,'pos.exe') and time.monotonic()<deadline:
        time.sleep(.25)
    if updater.installed_pos_image_present(root,'pos.exe'):
        return {'state':'another_instance_running'}
    if not updater.recover_sherif_update(root):
        return {'state':'recovery_not_required'}
    process=subprocess.Popen([str(root/'pos.exe')],cwd=str(root),stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    return {'state':'rolled_back_and_restarted','pid':process.pid}


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--root',required=True)
    parser.add_argument('--timeout',type=float,default=45)
    parser.add_argument('--owner-pid',type=int)
    parser.add_argument('--exit-ticket')
    parser.add_argument('--recover-after-startup-exit',action='store_true')
    args=parser.parse_args()
    if args.recover_after_startup_exit:
        if args.owner_pid is None or args.exit_ticket is not None:parser.error('startup recovery requires owner-pid only')
        result=recover_after_startup_exit(args.root,args.owner_pid)
    else:
        if (args.owner_pid is None) != (args.exit_ticket is None):parser.error('owner-pid and exit-ticket are required together')
        result=run_after_safe_exit(args.root,args.owner_pid,args.exit_ticket) if args.owner_pid is not None else run(args.root,args.timeout)
    print(json.dumps(result,ensure_ascii=False))


if __name__=='__main__':main()

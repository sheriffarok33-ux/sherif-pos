import builtins
import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch
from pathlib import PosixPath
import central_updater as updater

class CloseTests(unittest.TestCase):
    def tearDown(self):
        for name in ('_abuzaid_browser_close_notices','_abuzaid_browser_close_requested','_abuzaid_program_exit_requested','_abuzaid_explicit_exit_thread','_abuzaid_update_quiescing'):
            if hasattr(builtins,name): delattr(builtins,name)
    def test_frozen_sherif_does_not_start_legacy_update_service(self):
        # pos.exe uses the signed independent SHERIF channel bootstrap in main.py.
        # The legacy updater must not start a second worker for the same app.
        with patch.object(updater, 'Path', PosixPath), patch.object(updater.os, 'name', 'nt'), \
             patch.object(updater.sys, 'frozen', True, create=True), \
             patch.object(updater.sys, 'executable', 'C:/app/pos.exe'), \
             patch.object(updater, 'start_sherif_update_service') as update, \
             patch.object(updater, 'start_idle_monitor') as monitor:
            updater.start_update_service('root')
        update.assert_not_called()
        monitor.assert_not_called()
    def test_close_preserves_active_window_and_unconfirmed_carts(self):
        class Manager:
            active=True
            def list_active_sessions(self): return [1] if self.active else []
            def list_sessions(self): return []
        class Runtime: _session_mgr=Manager()
        builtins._abuzaid_browser_close_notices={'s':{'handled':False,'at':time.monotonic()-31}}
        with patch.object(updater,'try_idle_shutdown') as shutdown:
            self.assertFalse(updater.try_browser_close('root',Runtime()))
            self.assertTrue(builtins._abuzaid_browser_close_notices['s']['handled'])
            shutdown.assert_not_called()
            Runtime._session_mgr.active=False
            builtins._abuzaid_browser_close_notices['s']['handled']=False
            with patch.object(updater,'session_idle_reason',return_value=None), patch.object(updater,'durable_carts_match',return_value=False):
                self.assertFalse(updater.try_browser_close('root',Runtime()))
                shutdown.assert_not_called()
    def test_safe_close_runs_existing_shutdown(self):
        class Manager:
            def list_active_sessions(self): return []
            def list_sessions(self): return []
        class Runtime: _session_mgr=Manager()
        builtins._abuzaid_browser_close_notices={'s':{'handled':False,'at':time.monotonic()-31}}
        with patch.object(updater,'session_idle_reason',return_value=None), patch.object(updater,'durable_carts_match',return_value=True), \
             patch.object(updater,'_explicit_exit_ticket'), patch.object(updater,'try_idle_shutdown',return_value=True) as shutdown:
            self.assertTrue(updater.try_browser_close('root',Runtime()))
            shutdown.assert_called_once_with('root',unittest.mock.ANY,explicit=True)
    def test_saved_draft_and_committed_receipt_do_not_block_explicit_close(self):
        class Manager:
            def list_sessions(self):
                return [type('Info',(),{'session':type('Session',(),{'session_state':{
                    'cart':[{'id':1}],'pos_success_pending':True,
                    '_sale_in_progress':False,'_sale_draft_save_failed':False,
                    '_update_operation_in_progress':False}})()})()]
        class Runtime:
            _session_mgr=Manager()
        class Thread:
            def __init__(self,*args,**kwargs): self.started=False
            def is_alive(self): return False
            def start(self): self.started=True
        with patch('streamlit.runtime.Runtime.instance',return_value=Runtime()), \
             patch.object(updater,'_explicit_exit_ticket'), \
             patch.object(updater,'draft_pending',side_effect=AssertionError('persisted draft must not block close')), \
             patch.object(updater.threading,'Thread',Thread):
            self.assertTrue(updater.request_program_exit('root'))
        self.assertTrue(builtins._abuzaid_browser_close_requested)

    def test_close_does_not_wait_for_background_sync_or_pending_queue(self):
        class Lock:
            def acquire(self,blocking=False): return True
            def release(self): pass
        class ForbiddenSyncLock:
            def acquire(self,blocking=False): raise AssertionError('must not wait for sync cycle')
            def release(self): pass
        class Manager:
            def list_sessions(self): return []
            def list_active_sessions(self): return []
        class Runtime:
            _session_mgr=Manager()
            def stop(self): self.stopped=True
            stopped=False
        sync=type('Sync',(),{'_LOCK':Lock(),'_STATUS':{'state':'checking'},'_STOP':threading.Event(),'_PENDING':'pending'})()
        store=type('Store',(),{'_LOCK':Lock(),'_SYNC_LOCK':ForbiddenSyncLock()})()
        old_status=dict(updater._STATUS)
        builtins._abuzaid_program_exit_requested=True
        builtins._abuzaid_browser_close_requested=True
        try:
            with patch.dict(sys.modules,{'auto_sync':sync,'offline_store':store}), \
                 patch.object(updater,'session_idle_reason',return_value=None), \
                 patch.object(updater,'durable_carts_match',return_value=True), \
                 patch.object(updater,'arm_stopped_update_exit'):
                self.assertTrue(updater.try_idle_shutdown('root',Runtime(),explicit=True))
            self.assertTrue(sync._STOP.is_set())
            self.assertIsNone(sync._PENDING)
        finally:
            updater._STATUS.clear();updater._STATUS.update(old_status)
            builtins._abuzaid_program_exit_requested=False
            builtins._abuzaid_browser_close_requested=False
            builtins._abuzaid_update_quiescing=False

    def test_startup_handoff_schedules_staged_update_before_ui(self):
        class Entry:
            def __init__(self, present): self.present=present
            def is_file(self): return self.present
        class Stage:
            def __truediv__(self, name): return Entry(True)
        def checked(root, relative):
            if relative == 'SHERIF_update_worker.exe': return Entry(True)
            if relative == '.updates/sherif/transaction.json': return Entry(False)
            if relative == '.updates/sherif': return Stage()
            raise AssertionError(relative)
        root=PosixPath('/tmp/SHERIF')
        with patch.object(updater,'Path',PosixPath), patch.object(updater.os,'name','nt'), \
             patch.object(updater.sys,'frozen',True,create=True), \
             patch.object(updater.sys,'executable','C:/app/pos.exe'), \
             patch.object(updater,'checked_path',side_effect=checked), \
             patch.object(updater,'schedule_sherif_after_exit',return_value=True) as schedule:
            self.assertTrue(updater.startup_update_handoff(root))
        schedule.assert_called_once_with(root.resolve(),clean_exit=True)

    def test_signed_update_trial_starts_before_recovery_handoff(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder).resolve()
            stage=root/'.updates'/'sherif'
            stage.mkdir(parents=True)
            image=b'current signed trial executable'
            executable=root/'pos.exe'
            executable.write_bytes(image)
            (root/'SHERIF_update_worker.exe').write_bytes(b'MZ-worker')
            (stage/'transaction.json').write_text(json.dumps({
                'new_sha256':hashlib.sha256(image).hexdigest()
            }),encoding='utf-8')
            with patch.object(updater,'Path',PosixPath), patch.object(updater.os,'name','nt'), \
                 patch.object(updater.sys,'frozen',True,create=True), \
                 patch.object(updater.sys,'executable',str(executable)), \
                 patch.dict(os.environ,{'SHERIF_UPDATE_HEALTH_NONCE':'a'*32}):
                self.assertFalse(updater.startup_update_handoff(root))

if __name__=='__main__':unittest.main()

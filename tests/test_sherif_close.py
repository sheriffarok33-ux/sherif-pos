import builtins
import time
import unittest
from unittest.mock import patch
from pathlib import PosixPath
import central_updater as updater

class CloseTests(unittest.TestCase):
    def tearDown(self):
        for name in ('_abuzaid_browser_close_notices','_abuzaid_browser_close_requested','_abuzaid_program_exit_requested'):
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
if __name__=='__main__':unittest.main()

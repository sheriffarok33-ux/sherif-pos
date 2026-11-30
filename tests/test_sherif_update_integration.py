import builtins
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import central_updater as u


class UpdateIntegrationTests(unittest.TestCase):
    def test_health_marker_requires_valid_nonce_and_valid_release(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root/'APP_VERSION.json').write_text(json.dumps({'version':'1.0.4','component':'windows','release_seq':76,'numbering_epoch':2,'update_number':28}))
            nonce = 'a'*32
            with patch.dict(os.environ, {'SHERIF_UPDATE_HEALTH_NONCE':nonce}):
                u.mark_update_healthy(root)
            marker = json.loads((root/'.updates/sherif'/('health-'+nonce+'.json')).read_text())
            self.assertEqual(marker['state'], 'ready')
            self.assertEqual(marker['pid'], os.getpid())
            with patch.dict(os.environ, {'SHERIF_UPDATE_HEALTH_NONCE':'../unsafe'}):
                u.mark_update_healthy(root)
            self.assertEqual(len(list((root/'.updates/sherif').glob('health-*'))), 1)

    def test_service_stages_then_starts_independent_worker(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root/'sherif_update_worker.exe').write_bytes(b'fixture')
            callbacks = []
            class Thread:
                def __init__(self, target, **kwargs): callbacks.append(target)
                def start(self): pass
            try:
                with patch.object(u.threading, 'Thread', Thread), patch.object(u, 'device_identity', return_value=None), \
                     patch.object(u, 'discover_and_stage_sherif_release') as stage, \
                     patch.object(u.subprocess, 'Popen') as launch:
                    u.start_sherif_update_service(root)
                    callbacks[0]()
                stage.assert_called_once_with(root, 'sheriffarok33-ux', 'sherif-pos', None)
                self.assertEqual(launch.call_args.args[0][1:], ['--root', str(root), '--wait'])
            finally:
                if hasattr(builtins, '_sherif_update_service_started'):
                    del builtins._sherif_update_service_started


if __name__ == '__main__': unittest.main()

import builtins
import json
import os
import tempfile
import unittest
from pathlib import Path, PosixPath
from unittest.mock import patch
import central_updater as u


class UpdateIntegrationTests(unittest.TestCase):
    def test_signed_version_metadata_is_persisted_and_rollback_restores_previous(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            installed = {
                "version": "1.0.14", "component": "windows", "release_seq": 86,
                "numbering_epoch": 2, "update_number": 38,
            }
            previous = {
                "version": "1.0.13", "component": "windows", "release_seq": 85,
                "numbering_epoch": 2, "update_number": 37,
            }
            u._write_installed_metadata(root, installed)
            self.assertEqual(u.version_info(root)["release_seq"], 86)
            u._write_installed_metadata(root, previous)
            self.assertEqual(u.version_info(root)["version"], "1.0.13")
            self.assertEqual(u.version_info(root)["release_seq"], 85)

    def tearDown(self):
        if hasattr(builtins, "_sherif_update_service_started"):
            delattr(builtins, "_sherif_update_service_started")
        if hasattr(builtins, "_sherif_channel_thread"):
            delattr(builtins, "_sherif_channel_thread")

    def test_health_marker_requires_valid_nonce_and_valid_release(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "APP_VERSION.json").write_text(json.dumps({
                "version": "1.0.4", "component": "windows", "release_seq": 76,
                "numbering_epoch": 2, "update_number": 28,
            }), encoding="utf-8")
            nonce = "a" * 32
            with patch.object(u, "Path", PosixPath), patch.object(u.os, "name", "nt"), \
                 patch.object(u.sys, "frozen", True, create=True), \
                 patch.object(u.sys, "executable", "C:/app/pos.exe"), \
                 patch.object(u, "ROOT", root), \
                 patch.dict(os.environ, {"SHERIF_UPDATE_HEALTH_NONCE": nonce}):
                u.mark_update_healthy(root)
            marker = json.loads((root / ".updates/sherif" / ("health-" + nonce + ".json")).read_text())
            self.assertEqual(marker["state"], "ready")
            self.assertEqual(marker["release_seq"], 76)
            self.assertEqual(marker["pid"], os.getpid())
            with patch.object(u, "Path", PosixPath), patch.object(u.os, "name", "nt"), \
                 patch.object(u.sys, "frozen", True, create=True), \
                 patch.object(u.sys, "executable", "C:/app/pos.exe"), \
                 patch.object(u, "ROOT", root), \
                 patch.dict(os.environ, {"SHERIF_UPDATE_HEALTH_NONCE": "../unsafe"}):
                u.mark_update_healthy(root)
            self.assertEqual(len(list((root / ".updates/sherif").glob("health-*"))), 1)

    def test_service_stages_only_when_signed_channel_is_provisioned(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            data_root = root / "data"
            data_root.mkdir()
            (data_root / "SHERIF_UPDATE_CHANNEL.json").write_text(json.dumps({
                "enabled": True, "provider": "github", "owner": "sheriffarok33-ux",
                "repository": "sherif-pos",
            }), encoding="utf-8")
            (root / "update_public_keys.json").write_text(json.dumps({"test-key": {"e": 65537, "n": "f"} }))
            baseline = root / ".updates/sherif/last-good-envelope.json"
            baseline.parent.mkdir(parents=True)
            baseline.write_text(json.dumps({"payload": "test", "signature": "test", "key_id": "test-key"}))
            callbacks = []

            class Thread:
                def __init__(self, target, **kwargs):
                    callbacks.append(target)
                def start(self):
                    pass

            with patch.object(u, "Path", PosixPath), patch.object(u.os, "name", "nt"), \
                 patch.object(u.sys, "frozen", True, create=True), \
                 patch.object(u.sys, "executable", "C:/app/pos.exe"), \
                 patch.object(u.threading, "Thread", Thread), \
                 patch.object(u, "device_identity", return_value=None), \
                 patch.object(u, "verify_envelope", return_value={"component": "windows"}), \
                 patch.object(u, "prepare_and_schedule_sherif_release", return_value={"state": "staged"}) as stage, \
                 patch.object(u, "start_idle_monitor") as monitor:
                self.assertTrue(u.start_sherif_update_service(root, data_root=data_root, interval=60))
                callbacks[0]()
            stage.assert_called_once_with(root.resolve(), "sheriffarok33-ux", "sherif-pos", release_tag=None)
            monitor.assert_called_once_with(root.resolve())

    def test_service_does_not_start_without_explicit_channel(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with patch.object(u, "Path", PosixPath), patch.object(u.os, "name", "nt"), \
                 patch.object(u.sys, "frozen", True, create=True), \
                 patch.object(u.sys, "executable", "C:/app/pos.exe"):
                self.assertFalse(u.start_sherif_update_service(root, data_root=root))


if __name__ == "__main__":
    unittest.main()

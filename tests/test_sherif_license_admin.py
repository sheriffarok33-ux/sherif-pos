import base64
import contextlib
import io
import json
import tempfile
import unittest
import uuid
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import sherif_licensing
from tools import sherif_license_admin as admin


class LicenseAdminTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.key_path = self.root / "license.pem"
        self.registry_path = self.root / "registry.json"
        self.private = Ed25519PrivateKey.generate()
        self.key_path.write_bytes(self.private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))
        self.public = self.private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.public_b64 = base64.b64encode(self.public).decode("ascii")
        self.patches = [
            patch.object(admin, "KEY", self.key_path),
            patch.object(admin, "REGISTRY", self.registry_path),
            patch.object(admin, "PUBLIC_KEY_B64", self.public_b64),
            patch.object(sherif_licensing, "LICENSE_PUBLIC_KEY_B64", self.public_b64),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def test_issue_is_signed_and_registered(self):
        output = self.root / "license.json"
        args = Namespace(
            fingerprint="a" * 64,
            company="Synthetic SHERIF",
            days=0,
            output=str(output),
        )
        with contextlib.redirect_stdout(io.StringIO()):
            admin.issue(args)
        doc = json.loads(output.read_text(encoding="utf-8"))
        verified = sherif_licensing.verify_document(doc, "a" * 64, "Synthetic SHERIF")
        registry = json.loads(self.registry_path.read_text(encoding="utf-8"))
        self.assertEqual(registry["licenses"][verified["license_id"]]["state"], "active")

    def test_revoke_output_collision_does_not_mutate_registry(self):
        license_id = str(uuid.uuid4())
        admin.write_json(self.registry_path, {
            "schema": 1,
            "licenses": {license_id: {"company": "Synthetic", "state": "active"}},
        })
        output = self.root / "existing.json"
        output.write_text("keep", encoding="utf-8")
        args = Namespace(license_id=license_id, output=str(output))
        with self.assertRaises(SystemExit):
            admin.revoke(args)
        registry = json.loads(self.registry_path.read_text(encoding="utf-8"))
        self.assertEqual(registry["licenses"][license_id]["state"], "active")
        self.assertEqual(output.read_text(encoding="utf-8"), "keep")

    def test_signing_key_must_match_client_verifier(self):
        wrong_key = Ed25519PrivateKey.generate()
        self.key_path.write_bytes(wrong_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ))
        with self.assertRaises(SystemExit):
            admin.private_key()


if __name__ == "__main__":
    unittest.main()

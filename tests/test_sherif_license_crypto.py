import base64
import unittest
import uuid
from datetime import datetime, timezone
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

import sherif_licensing as licensing


class LicenseCryptoTests(unittest.TestCase):
    def setUp(self):
        self.private = Ed25519PrivateKey.generate()
        public = self.private.public_key().public_bytes(
            serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        self.public_b64 = base64.b64encode(public).decode("ascii")
        self.now = datetime(2026, 12, 6, 12, tzinfo=timezone.utc)

    def signed(self, payload):
        signature = self.private.sign(licensing._canonical(payload))
        return {"payload": payload, "signature": base64.urlsafe_b64encode(signature).decode().rstrip("=")}

    def test_license_signature_and_machine_binding(self):
        fingerprint = licensing.device_fingerprint({"machine_guid": "synthetic-device"})
        payload = {
            "schema": licensing.SCHEMA,
            "product": licensing.PRODUCT,
            "license_id": str(uuid.uuid4()),
            "company": "Synthetic SHERIF",
            "device_fingerprint": fingerprint,
            "issued_at": "2026-12-06T11:00:00Z",
            "expires_at": None,
            "grace_days": 30,
            "features": ["pos"],
        }
        with patch.object(licensing, "LICENSE_PUBLIC_KEY_B64", self.public_b64):
            verified = licensing.verify_document(self.signed(payload), fingerprint, "Synthetic SHERIF", self.now)
            self.assertEqual(verified["company"], "Synthetic SHERIF")
            with self.assertRaises(licensing.LicenseError):
                licensing.verify_document(self.signed(payload), "0" * 64, now=self.now)

    def test_revocation_signature_and_tenant_scoped_operator_token(self):
        tenant = str(uuid.uuid4())
        revoked_id = str(uuid.uuid4())
        revocations = self.signed({
            "schema": licensing.SCHEMA,
            "product": licensing.PRODUCT,
            "generated_at": "2026-12-06T11:00:00Z",
            "expires_at": "2026-12-13T11:00:00Z",
            "revoked_license_ids": [revoked_id],
        })
        operator = self.signed({
            "schema": licensing.SCHEMA,
            "product": licensing.PRODUCT,
            "purpose": "sherif-license-operator",
            "tenant_id": tenant,
            "issued_at": "2026-12-06T11:00:00Z",
            "expires_at": "2026-12-06T13:00:00Z",
            "nonce": "a" * 32,
        })
        with patch.object(licensing, "LICENSE_PUBLIC_KEY_B64", self.public_b64):
            state = licensing.verify_revocation_bundle(revocations, now=self.now)
            self.assertIn(revoked_id, state["revoked_license_ids"])
            self.assertTrue(licensing.verify_owner_operator_token(operator, tenant, now=self.now))
            with self.assertRaises(licensing.LicenseError):
                licensing.verify_owner_operator_token(operator, str(uuid.uuid4()), now=self.now)

    def test_tampered_license_signature_is_rejected(self):
        payload = {
            "schema": licensing.SCHEMA,
            "product": licensing.PRODUCT,
            "license_id": str(uuid.uuid4()),
            "company": "Synthetic SHERIF",
            "device_fingerprint": "1" * 64,
            "issued_at": "2026-12-06T11:00:00Z",
            "expires_at": None,
            "grace_days": 30,
        }
        envelope = self.signed(payload)
        envelope["payload"]["company"] = "Tampered"
        with patch.object(licensing, "LICENSE_PUBLIC_KEY_B64", self.public_b64):
            with self.assertRaises(licensing.LicenseError):
                licensing.verify_document(envelope, now=self.now)


if __name__ == "__main__":
    unittest.main()

import json
import sqlite3
import unittest
import uuid
from unittest.mock import Mock, patch

import requests

import offline_store


class _LocalConnection:
    def __init__(self):
        self.raw = sqlite3.connect(":memory:")
        self.raw.row_factory = sqlite3.Row
        self.raw.executescript("""
            CREATE TABLE erp_outbox(
                transaction_uuid TEXT PRIMARY KEY, device_id TEXT, actor_id INTEGER,
                payload_json TEXT NOT NULL, payload_hash TEXT NOT NULL, source TEXT NOT NULL,
                sync_status TEXT NOT NULL DEFAULT 'pending', sync_error TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP, synced_at TEXT);
            CREATE TABLE sync_queue(transaction_uuid TEXT, sync_status TEXT, sync_error TEXT);
            CREATE TABLE erp_id_map(table_name TEXT, local_id INTEGER, remote_id INTEGER,
                PRIMARY KEY(table_name, local_id));
        """)
        self.transaction_uuid = str(uuid.uuid4())
        self.payload_hash = "a" * 64
        self.raw.execute("""INSERT INTO erp_outbox
            (transaction_uuid,device_id,actor_id,payload_json,payload_hash,source)
            VALUES(?,?,?,?,?,'capture')""", (self.transaction_uuid, str(uuid.uuid4()), 12,
             json.dumps({"protocol": 1, "events": []}), self.payload_hash))
        self.raw.execute("INSERT INTO sync_queue(transaction_uuid,sync_status) VALUES(?,'pending')",
                         (self.transaction_uuid,))
        self.raw.commit()

    def execute(self, sql, params=()):
        return self.raw.execute(sql, params)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        pass


class StructuredSyncResilienceTests(unittest.TestCase):
    def test_outage_keeps_event_pending_and_reconnect_sends_it_once(self):
        conn = _LocalConnection()
        response = type("Response", (), {
            "raise_for_status": lambda self: None,
            "json": lambda self: {"transaction_uuid": conn.transaction_uuid,
                                  "payload_hash": conn.payload_hash, "mappings": []},
        })()
        request = Mock(side_effect=[requests.ConnectionError("offline"), response])
        with patch.object(offline_store, "get_local_connection", side_effect=lambda **_kwargs: conn), \
             patch.object(offline_store, "sync_is_paused", return_value=False), \
             patch.object(offline_store, "recover_erp_changes"), \
             patch.object(offline_store, "migrate_legacy_erp_queue"), \
             patch.object(offline_store, "_request_with_auth_retry", request):
            self.assertEqual(offline_store.sync_structured_erp(), (0, 1))
            pending = conn.execute("SELECT sync_status,sync_error FROM erp_outbox").fetchone()
            self.assertEqual(pending["sync_status"], "pending")
            self.assertTrue(pending["sync_error"])

            self.assertEqual(offline_store.sync_structured_erp(), (1, 0))
            synced = conn.execute("SELECT sync_status,sync_error FROM erp_outbox").fetchone()
            self.assertEqual(synced["sync_status"], "synced")
            self.assertIsNone(synced["sync_error"])
            self.assertEqual(conn.execute("SELECT sync_status FROM sync_queue").fetchone()[0], "synced")

            self.assertEqual(offline_store.sync_structured_erp(), (0, 0))
            self.assertEqual(request.call_count, 2)
        conn.raw.close()


if __name__ == "__main__":
    unittest.main()

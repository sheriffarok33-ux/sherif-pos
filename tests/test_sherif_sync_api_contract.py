import json
import copy
import sys
import types
import unittest
import uuid
import hashlib

from sherif_sync_api import SyncPayloadError, parse_invoice_payload, parse_offline_auth_hash


class _Cursor:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows


class _MemoryConnection:
    """Small in-memory PostgreSQL-contract fake; creates no database files."""
    def __init__(self, generation):
        self.generation = generation
        self.state = {
            "branch": (7, "Test", "فرع", "", True),
            "user": (12,),
            "item_qty": {31: 10.0},
            "batches": [(101, 4.0), (102, 3.0)],
            "invoices": {},
            "receipts": {},
            "next_id": 1,
        }
        self.before = None

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if "to_regclass('invoices')" in q:
            return _Cursor([("invoices",)])
        if "to_regclass('branch_reset_state')" in q:
            return _Cursor([(None,)])
        if q.startswith(("create ", "alter ", "select pg_advisory", "create unique")):
            return _Cursor()
        if q == "begin":
            self.before = copy.deepcopy(self.state)
            return _Cursor()
        if q.startswith("select generation from sherif_sync_branch_state"):
            return _Cursor([(self.generation,)] if params[1] == 7 else [])
        if q.startswith("select payload_hash,remote_invoice_id,invoice_number,total_amount,branch_id,sync_generation from sherif_sync_invoice_receipts"):
            row = self.state["receipts"].get(str(params[1]))
            return _Cursor([row] if row else [])
        if q.startswith("select id,branch_name,branch_type,location,is_active from branches"):
            return _Cursor([self.state["branch"]] if params[0] == 7 else [])
        if q.startswith("select id from users where id="):
            return _Cursor([self.state["user"]] if tuple(params) == (12, 7) else [])
        if q.startswith("select id from invoices where branch_id="):
            row = next((r for r in self.state["invoices"].values() if (r["branch_id"], r["invoice_number"]) == tuple(params)), None)
            return _Cursor([(row["id"],)] if row else [])
        if q.startswith("insert into invoices"):
            invoice_id = self.state["next_id"]
            self.state["next_id"] += 1
            self.state["invoices"][invoice_id] = {
                "id": invoice_id, "branch_id": params[0], "total_amount": params[4],
                "offline_uuid": str(params[8]), "invoice_number": params[9],
            }
            return _Cursor([(invoice_id,)])
        if q.startswith("select id from items where id="):
            return _Cursor([(params[0],)] if params[0] in self.state["item_qty"] and params[1] == 7 else [])
        if q.startswith("select id,remaining_quantity from inventory_batches"):
            return _Cursor(list(self.state["batches"]))
        if q.startswith("update inventory_batches set remaining_quantity="):
            amount, batch_id = params
            self.state["batches"] = [(i, qty - amount if i == batch_id else qty) for i, qty in self.state["batches"]]
            return _Cursor()
        if q.startswith("update items set quantity="):
            amount, item_id, branch_id = params
            self.state["item_qty"][item_id] -= amount
            return _Cursor()
        if q.startswith("select id from customers where phone=") or q.startswith("select id from customers where id="):
            return _Cursor()
        if q.startswith("insert into sherif_sync_invoice_receipts"):
            tenant, identity, digest, branch, generation, invoice_id, number, total = params
            self.state["receipts"][str(identity)] = (digest, invoice_id, number, total, branch, generation)
            return _Cursor()
        if q == "commit":
            self.before = None
            return _Cursor()
        if q == "rollback":
            if self.before is not None:
                self.state = self.before
                self.before = None
            return _Cursor()
        raise AssertionError("Unexpected SQL in in-memory sync test: " + q)

    def commit(self):
        return self.execute("COMMIT")

    def rollback(self):
        return self.execute("ROLLBACK")

    def close(self):
        pass


class _FakeApp:
    def __init__(self, **_kwargs):
        self.routes = {}

    def _route(self, path):
        def register(function):
            self.routes[path] = function
            return function
        return register

    get = _route
    post = _route
    put = _route


class _HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class _CompareCursor:
    def __init__(self, rows=(), columns=()):
        self.rows = list(rows)
        self.description = [(name,) for name in columns]

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows


class _CompareConnection:
    def __init__(self):
        self.item_query = None
        self.commits = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if q.startswith("select id,branch_name,branch_type,location,is_active from branches"):
            return _CompareCursor([(7, "Test", "Branch", "", True)])
        if q.startswith("select id,branch_id,item_name,quantity,buy_price,sale_price,avg_cost from items"):
            self.item_query = (q, params)
            self.asserted_branch, requested = params
            rows = [(31, 7, "Test Item", 12.0, 2.0, 3.0, 2.5)] if self.asserted_branch == 7 and 31 in requested else []
            return _CompareCursor(rows, ("id", "branch_id", "item_name", "quantity", "buy_price", "sale_price", "avg_cost"))
        raise AssertionError("Unexpected SQL in item comparison test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class ItemComparisonRouteTests(unittest.TestCase):
    def _route(self, connection):
        from sherif_sync_api import install_sync_routes
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_sync_routes(app, lambda: connection,
                                lambda _request: {"id": 12, "role": "Cashier", "branch_id": "7"},
                                lambda: str(uuid.UUID(int=1)))
            return app.routes["/sync/items/compare"]
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_comparison_is_read_only_and_branch_scoped(self):
        connection = _CompareConnection()
        result = self._route(connection)({"item_ids": [31, 999, 31]}, {"id": 12, "role": "Cashier", "branch_id": 7}, connection)
        self.assertEqual(result["branch_id"], 7)
        self.assertEqual(result["items"], [{"id": 31, "branch_id": 7, "item_name": "Test Item", "quantity": 12.0, "buy_price": 2.0, "sale_price": 3.0, "avg_cost": 2.5}])
        self.assertEqual(connection.item_query[1], (7, [31, 999]))
        self.assertEqual(connection.commits, 1)

    def test_comparison_rejects_invalid_item_ids_before_database_access(self):
        connection = _CompareConnection()
        with self.assertRaises(_HTTPException) as caught:
            self._route(connection)({"item_ids": [0]}, {"id": 12, "role": "Cashier", "branch_id": 7}, connection)
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIsNone(connection.item_query)


class _TransferReceiptConnection:
    def __init__(self, generation, status="بانتظار تأكيد الكاشير", to_branch=7):
        self.generation = generation
        self.transfer = [501, to_branch, status, None]
        self.commits = 0
        self.rollbacks = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if "to_regclass('invoices')" in q:
            return _CompareCursor([("invoices",)])
        if q.startswith(("create ", "alter ", "create unique")):
            return _CompareCursor()
        if q.startswith("select id,branch_name,branch_type,location,is_active from branches"):
            return _CompareCursor([(7, "Test", "Branch", "", True)] if params == (7,) else [])
        if q.startswith("select generation from sherif_sync_branch_state"):
            return _CompareCursor([(self.generation,)] if params[1] == 7 else [])
        if q.startswith("select id,to_branch_id,status,received_by from transfer_logs"):
            return _CompareCursor([tuple(self.transfer)] if params == (501,) else [])
        if q.startswith("update transfer_logs set status="):
            status, receiver, transfer_id, branch_id, expected = params
            if self.transfer[0] == transfer_id and self.transfer[1] == branch_id and self.transfer[2] == expected:
                self.transfer[2], self.transfer[3] = status, receiver
                return _CompareCursor([(transfer_id, branch_id, status)])
            return _CompareCursor()
        raise AssertionError("Unexpected SQL in transfer receipt test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


class TransferReceiptRouteTests(unittest.TestCase):
    def _route(self, connection):
        from sherif_sync_api import install_sync_routes
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_sync_routes(app, lambda: connection,
                                lambda _request: {"id": 12, "username": "cashier", "role": "Cashier", "branch_id": "7"},
                                lambda: str(uuid.UUID(int=1)))
            return app.routes["/sync/transfer-receipt"]
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_receipt_is_branch_scoped_and_idempotent(self):
        generation = str(uuid.uuid4())
        connection = _TransferReceiptConnection(generation)
        route = self._route(connection)
        actor = {"id": 12, "username": "cashier", "role": "Cashier", "branch_id": 7}
        body = {"transfer_id": 501, "branch_id": 7, "sync_generation": generation}
        first = route(body, actor, connection)
        second = route(body, actor, connection)
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["status"], "مكتملة ومستلمة بواسطة الكاشير: cashier")
        self.assertEqual(connection.commits, 3)  # One schema initialization, then one commit per receipt response.

    def test_receipt_rejects_branch_and_generation_mismatch(self):
        generation = str(uuid.uuid4())
        connection = _TransferReceiptConnection(generation)
        route = self._route(connection)
        actor = {"id": 12, "username": "cashier", "role": "Cashier", "branch_id": 7}
        with self.assertRaises(_HTTPException) as branch_error:
            route({"transfer_id": 501, "branch_id": 8, "sync_generation": generation}, actor, connection)
        self.assertEqual(branch_error.exception.status_code, 403)
        with self.assertRaises(_HTTPException) as generation_error:
            route({"transfer_id": 501, "branch_id": 7, "sync_generation": str(uuid.uuid4())}, actor, connection)
        self.assertEqual(generation_error.exception.status_code, 409)
        self.assertEqual(connection.transfer[2], "بانتظار تأكيد الكاشير")


class _ShiftCloseConnection:
    def __init__(self, generation, shift_uuid, invoice_ids):
        self.generation = generation
        self.invoice_ids = set(invoice_ids)
        self.shift_uuid = shift_uuid
        self.receipt = None
        self.commits = 0
        self.rollbacks = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if "to_regclass('invoices')" in q:
            return _CompareCursor([("invoices",)])
        if q.startswith(("create ", "alter ", "create unique")):
            return _CompareCursor()
        if q.startswith("select id,branch_name,branch_type,location,is_active from branches"):
            return _CompareCursor([(7, "Test", "Branch", "", True)] if params == (7,) else [])
        if q.startswith("select generation from sherif_sync_branch_state"):
            return _CompareCursor([(self.generation,)] if params[1] == 7 else [])
        if q.startswith("select pg_advisory_xact_lock"):
            return _CompareCursor()
        if q.startswith("select offline_uuid,sync_generation,shift_uuid,source_device_id,total_amount from invoices"):
            branch_id, requested = params
            rows = [(identity, self.generation, self.shift_uuid, "device-a", 12.5)
                    for identity in self.invoice_ids & set(map(str, requested))] if branch_id == 7 else []
            return _CompareCursor(rows)
        if q.startswith("select invoice_ids_hash,sync_generation,invoice_count,invoice_total,shift_uuid from sherif_sync_shift_receipts"):
            return _CompareCursor([self.receipt] if self.receipt else [])
        if q.startswith("insert into sherif_sync_shift_receipts"):
            tenant, branch, day, number, shift_uuid, device, generation, count, total, digest = params
            self.receipt = (digest, generation, count, total, shift_uuid)
            return _CompareCursor()
        raise AssertionError("Unexpected SQL in shift close test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def close(self):
        pass


class ShiftCloseRouteTests(unittest.TestCase):
    def _route(self, connection):
        from sherif_sync_api import install_sync_routes
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_sync_routes(app, lambda: connection,
                                lambda _request: {"id": 12, "username": "cashier", "role": "Cashier", "branch_id": "7"},
                                lambda: str(uuid.UUID(int=1)))
            return app.routes["/sync/shift-close"]
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_close_receipt_is_idempotent_and_does_not_replay_invoice(self):
        generation, shift_uuid, invoice_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        connection = _ShiftCloseConnection(generation, shift_uuid, [invoice_id])
        route = self._route(connection)
        actor = {"id": 12, "username": "cashier", "role": "Cashier", "branch_id": 7}
        body = {"branch_id": 7, "shift_date": "2026-12-08", "shift_number": 1,
                "shift_uuid": shift_uuid, "device_id": "device-a", "sync_generation": generation,
                "invoice_uuids": [invoice_id]}
        first = route(body, actor, connection)
        second = route(body, actor, connection)
        self.assertEqual(first["invoice_count"], 1)
        self.assertEqual(first["invoice_total"], "12.5")
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(connection.commits, 3)

    def test_close_rejects_other_branch_and_unsynced_invoice(self):
        generation, shift_uuid, invoice_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        connection = _ShiftCloseConnection(generation, shift_uuid, [])
        route = self._route(connection)
        actor = {"id": 12, "username": "cashier", "role": "Cashier", "branch_id": 7}
        body = {"branch_id": 8, "shift_date": "2026-12-08", "shift_number": 1,
                "shift_uuid": shift_uuid, "device_id": "device-a", "sync_generation": generation,
                "invoice_uuids": [invoice_id]}
        with self.assertRaises(_HTTPException) as branch_error:
            route(body, actor, connection)
        self.assertEqual(branch_error.exception.status_code, 403)
        body["branch_id"] = 7
        with self.assertRaises(_HTTPException) as invoice_error:
            route(body, actor, connection)
        self.assertEqual(invoice_error.exception.status_code, 409)
        self.assertIsNone(connection.receipt)


class _ReceiptCheckConnection:
    def __init__(self, found_identity):
        self.found_identity = found_identity
        self.query_params = None
        self.commits = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if "to_regclass('invoices')" in q:
            return _CompareCursor([("invoices",)])
        if q.startswith(("create ", "alter ", "create unique")):
            return _CompareCursor()
        if q.startswith("select id,branch_name,branch_type,location,is_active from branches"):
            return _CompareCursor([(7, "Test", "Branch", "", True)] if params == (7,) else [])
        if q.startswith("select r.offline_uuid,r.remote_invoice_id,r.invoice_number,r.total_amount from sherif_sync_invoice_receipts"):
            self.query_params = params
            return _CompareCursor([(self.found_identity, 901, "INV-901", 12.5)] if self.found_identity in params[2] else [])
        raise AssertionError("Unexpected SQL in receipt check test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class InvoiceReceiptCheckRouteTests(unittest.TestCase):
    def _route(self, connection):
        from sherif_sync_api import install_sync_routes
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_sync_routes(app, lambda: connection,
                                lambda _request: {"id": 12, "role": "Cashier", "branch_id": "7"},
                                lambda: str(uuid.UUID(int=1)))
            return app.routes["/sync/receipts/check"]
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_read_only_check_returns_confirmed_and_missing_identities(self):
        found, missing = str(uuid.uuid4()), str(uuid.uuid4())
        connection = _ReceiptCheckConnection(found)
        result = self._route(connection)({"branch_id": 7, "offline_uuids": [found, missing, "legacy-identity-12345"]},
                                         {"id": 12, "role": "Cashier", "branch_id": 7}, connection)
        self.assertEqual(set(result["receipts"]), {found})
        self.assertTrue(result["receipts"][found]["confirmed"])
        self.assertEqual(result["missing"], ["legacy-identity-12345", missing])
        self.assertIs(result["read_only"], True)
        self.assertEqual(connection.commits, 2)  # Schema initialization and read transaction.

    def test_receipt_check_rejects_another_branch(self):
        identity = str(uuid.uuid4())
        connection = _ReceiptCheckConnection(identity)
        with self.assertRaises(_HTTPException) as caught:
            self._route(connection)({"branch_id": 8, "offline_uuids": [identity]},
                                    {"id": 12, "role": "Cashier", "branch_id": 7}, connection)
        self.assertEqual(caught.exception.status_code, 403)
        self.assertIsNone(connection.query_params)


class _ShiftSummaryConnection:
    def __init__(self):
        self.summary_params = None
        self.commits = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if "to_regclass('invoices')" in q:
            return _CompareCursor([("invoices",)])
        if q.startswith(("create ", "alter ", "create unique")):
            return _CompareCursor()
        if q.startswith("select id,branch_name,branch_type,location,is_active from branches"):
            return _CompareCursor([(7, "Test", "Branch", "", True)] if params == (7,) else [])
        if q.startswith("select count(*),coalesce(sum(invoice_count),0), coalesce(sum(invoice_total),0) from sherif_sync_shift_receipts"):
            self.summary_params = params
            return _CompareCursor([(2, 5, 83.75)])
        raise AssertionError("Unexpected SQL in shift summary test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class ShiftSummaryRouteTests(unittest.TestCase):
    def _route(self, connection):
        from sherif_sync_api import install_sync_routes
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_sync_routes(app, lambda: connection,
                                lambda _request: {"id": 12, "role": "Cashier", "branch_id": "7"},
                                lambda: str(uuid.UUID(int=1)))
            return app.routes["/sync/shift-summary"]
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_summary_is_confirmed_only_and_branch_date_scoped(self):
        connection = _ShiftSummaryConnection()
        result = self._route(connection)(7, "2026-12-08", {"id": 12, "role": "Cashier", "branch_id": 7}, connection)
        self.assertEqual(result, {"branch_id": 7, "shift_date": "2026-12-08", "shift_count": 2,
                                  "invoice_count": 5, "net_sales": "83.75", "invoices_total": "83.75",
                                  "confirmed_only": True})
        self.assertEqual(connection.summary_params, (str(uuid.UUID(int=1)), 7, "2026-12-08"))
        self.assertEqual(connection.commits, 2)

    def test_summary_rejects_another_branch_and_invalid_date(self):
        connection = _ShiftSummaryConnection()
        route = self._route(connection)
        with self.assertRaises(_HTTPException) as branch_error:
            route(8, "2026-12-08", {"id": 12, "role": "Cashier", "branch_id": 7}, connection)
        self.assertEqual(branch_error.exception.status_code, 403)
        with self.assertRaises(_HTTPException) as date_error:
            route(7, "not-a-date", {"id": 12, "role": "Cashier", "branch_id": 7}, connection)
        self.assertEqual(date_error.exception.status_code, 400)
        self.assertIsNone(connection.summary_params)


class _HeartbeatConnection:
    def __init__(self, device_id, token):
        self.device = (7, True, hashlib.sha256(token.encode("ascii")).hexdigest())
        self.device_id = device_id
        self.write = None
        self.commits = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if q.startswith("select branch_id,is_active,token_hash from branch_devices"):
            return _CompareCursor([self.device] if params == (self.device_id,) else [])
        if "to_regclass('invoices')" in q:
            return _CompareCursor([("invoices",)])
        if q.startswith(("create ", "alter ")):
            return _CompareCursor()
        if q.startswith("select id,branch_name,branch_type,location,is_active from branches"):
            return _CompareCursor([(7, "Test", "Branch", "", True)] if params == (7,) else [])
        if q.startswith("insert into branch_device_heartbeats"):
            self.write = params
            return _CompareCursor()
        raise AssertionError("Unexpected SQL in heartbeat test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class DeviceHeartbeatRouteTests(unittest.TestCase):
    def _route(self, connection):
        from sherif_sync_api import install_sync_routes
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_sync_routes(app, lambda: connection,
                                lambda _request: {"id": 12, "role": "Cashier", "branch_id": "7"},
                                lambda: str(uuid.UUID(int=1)))
            return app.routes["/sync/device-heartbeat"]
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_heartbeat_requires_device_token_and_updates_only_its_branch(self):
        device_id, token = str(uuid.uuid4()), "d" * 48
        connection = _HeartbeatConnection(device_id, token)
        request = types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": token})
        body = {"device_id": device_id, "branch_id": 7, "pending_invoices": 2, "pending_operations": 4}
        result = self._route(connection)(body, request, {"id": 12, "role": "Cashier", "branch_id": 7}, connection)
        self.assertTrue(result["accepted"])
        self.assertEqual(connection.write, (device_id, 7, 2, 4))
        self.assertEqual(connection.commits, 2)  # Shared schema initialization and heartbeat write.

    def test_heartbeat_rejects_bad_device_token_and_spoofed_branch(self):
        device_id, token = str(uuid.uuid4()), "d" * 48
        connection = _HeartbeatConnection(device_id, token)
        route = self._route(connection)
        actor = {"id": 12, "role": "Cashier", "branch_id": 7}
        body = {"device_id": device_id, "branch_id": 7, "pending_invoices": 0, "pending_operations": 0}
        bad_request = types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": "x" * 48})
        with self.assertRaises(_HTTPException) as token_error:
            route(body, bad_request, actor, connection)
        self.assertEqual(token_error.exception.status_code, 403)
        good_request = types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": token})
        body["branch_id"] = 8
        with self.assertRaises(_HTTPException) as branch_error:
            route(body, good_request, actor, connection)
        self.assertEqual(branch_error.exception.status_code, 403)
        self.assertIsNone(connection.write)


class _InvoiceNumberRangeConnection:
    def __init__(self, device_id, token, generation, max_existing=0):
        self.device_id = device_id
        self.generation = generation
        self.token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        self.max_existing = max_existing
        self.counter = 1
        self.reservations = {}
        self.commits = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if q.startswith("select branch_id,is_active,token_hash from branch_devices"):
            return _CompareCursor([(7, True, self.token_hash)] if params == (self.device_id,) else [])
        if "to_regclass('invoices')" in q:
            return _CompareCursor([("invoices",)])
        if q.startswith(("create ", "alter ")):
            return _CompareCursor()
        if q.startswith("select id,branch_name,branch_type,location,is_active from branches"):
            return _CompareCursor([(7, "Test", "Branch", "", True)] if params == (7,) else [])
        if q.startswith("select generation from sherif_sync_branch_state"):
            return _CompareCursor([(self.generation,)] if params == (str(uuid.UUID(int=1)), 7) else [])
        if q.startswith("select pg_advisory_xact_lock"):
            return _CompareCursor()
        if q.startswith("select branch_id,sync_generation,number_format,prefix,range_start,range_end from sherif_sync_invoice_number_ranges"):
            return _CompareCursor([self.reservations[(params[0], params[1], params[2])]]
                                  if (params[0], params[1], params[2]) in self.reservations else [])
        if q.startswith("select coalesce(max(case"):
            return _CompareCursor([(self.max_existing,)] if params == ("07", 7) else [(0,)])
        if q.startswith("insert into sherif_sync_invoice_number_counters"):
            return _CompareCursor()
        if q.startswith("select next_value from sherif_sync_invoice_number_counters"):
            return _CompareCursor([(self.counter,)])
        if q.startswith("update sherif_sync_invoice_number_counters set next_value="):
            self.counter = params[0]
            return _CompareCursor()
        if q.startswith("insert into sherif_sync_invoice_number_ranges"):
            tenant, branch, device, request_id, generation, prefix, start, end = params
            self.reservations[(tenant, device, request_id)] = (
                branch, generation, "fixed_v1", prefix, start, end)
            return _CompareCursor()
        raise AssertionError("Unexpected SQL in invoice number range test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class InvoiceNumberRangeRouteTests(unittest.TestCase):
    def _route(self, connection):
        from sherif_sync_api import install_sync_routes
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_sync_routes(app, lambda: connection,
                                lambda _request: {"id": 12, "role": "Cashier", "branch_id": "7"},
                                lambda: str(uuid.UUID(int=1)))
            return app.routes["/sync/invoice-number-range"]
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_range_reservation_starts_after_existing_invoice_and_is_idempotent(self):
        device_id, token, generation = str(uuid.uuid4()), "d" * 48, str(uuid.uuid4())
        request_id = str(uuid.uuid4())
        connection = _InvoiceNumberRangeConnection(device_id, token, generation, max_existing=1500)
        route = self._route(connection)
        request = types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": token})
        body = {"branch_id": 7, "request_uuid": request_id, "sync_generation": generation,
                "number_format": "fixed_v1"}
        actor = {"id": 12, "role": "Cashier", "branch_id": 7}
        first = route(body, request, actor, connection)
        second = route(body, request, actor, connection)
        self.assertEqual((first["start"], first["end"]), (1501, 2500))
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual((second["start"], second["end"]), (1501, 2500))
        self.assertEqual(connection.counter, 2501)
        self.assertEqual(first["device_id"], device_id)

    def test_range_reservation_rejects_bad_device_and_generation(self):
        device_id, token, generation = str(uuid.uuid4()), "d" * 48, str(uuid.uuid4())
        connection = _InvoiceNumberRangeConnection(device_id, token, generation)
        route = self._route(connection)
        body = {"branch_id": 7, "request_uuid": str(uuid.uuid4()), "sync_generation": generation,
                "number_format": "fixed_v1"}
        actor = {"id": 12, "role": "Cashier", "branch_id": 7}
        bad_request = types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": "x" * 48})
        with self.assertRaises(_HTTPException) as token_error:
            route(body, bad_request, actor, connection)
        self.assertEqual(token_error.exception.status_code, 403)
        request = types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": token})
        body["sync_generation"] = str(uuid.uuid4())
        with self.assertRaises(_HTTPException) as generation_error:
            route(body, request, actor, connection)
        self.assertEqual(generation_error.exception.status_code, 409)
        self.assertFalse(connection.reservations)


class _ContentReconciliationConnection:
    def __init__(self, device_id, token):
        self.device_id = device_id
        self.token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
        self.query = None
        self.query_params = None
        self.commits = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if q.startswith("select branch_id,is_active,token_hash from branch_devices"):
            return _CompareCursor([(7, True, self.token_hash)] if params == (self.device_id,) else [])
        if "to_regclass('invoices')" in q:
            return _CompareCursor([("invoices",)])
        if q.startswith(("create ", "alter ")):
            return _CompareCursor()
        if q.startswith("select id,branch_name,branch_type,location,is_active from branches"):
            return _CompareCursor([(7, "Test", "Branch", "", True)] if params == (7,) else [])
        if q.startswith("select column_name from information_schema.columns"):
            return _CompareCursor([(name,) for name in ("id", "branch_id", "item_code", "item_name", "quantity", "password")])
        if q.startswith('select "id","item_code","item_name","quantity" from "items"'):
            self.query, self.query_params = q, params
            return _CompareCursor([(51, "A1", "Apple", 3), (54, "B2", "Bread", 8), (59, "C3", "Coffee", 2)])
        raise AssertionError("Unexpected SQL in content reconciliation test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class ContentReconciliationRouteTests(unittest.TestCase):
    def _route(self, connection):
        from sherif_sync_api import install_sync_routes
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_sync_routes(app, lambda: connection,
                                lambda _request: {"id": 12, "role": "Cashier", "branch_id": "7"},
                                lambda: str(uuid.UUID(int=1)))
            return app.routes["/sync/content-reconciliation/page"]
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_page_is_keyset_paged_branch_scoped_and_excludes_credentials(self):
        from control_services import reconciliation_digest
        device_id, token = str(uuid.uuid4()), "d" * 48
        connection = _ContentReconciliationConnection(device_id, token)
        request = types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": token})
        body = {"branch_id": 7, "table": "items", "after_id": 50, "limit": 2,
                "columns": ["item_code", "item_name", "quantity", "password"]}
        actor = {"id": 12, "role": "Cashier", "branch_id": 7}
        result = self._route(connection)(body, request, actor, connection)
        self.assertTrue(result["read_only"])
        self.assertEqual(result["fields"], ["item_code", "item_name", "quantity"])
        self.assertEqual(result["missing_columns"], ["password"])
        self.assertEqual([row["remote_id"] for row in result["rows"]], [51, 54])
        self.assertFalse(result["complete"])
        self.assertEqual(result["next_id"], 54)
        self.assertNotIn("password", connection.query)
        self.assertEqual(connection.query_params, (7, 50, 3))
        self.assertEqual(result["rows"][0]["digest"], reconciliation_digest(
            {"item_code": "A1", "item_name": "Apple", "quantity": 3}, result["fields"]))

    def test_page_rejects_other_branch_and_unapproved_table(self):
        device_id, token = str(uuid.uuid4()), "d" * 48
        connection = _ContentReconciliationConnection(device_id, token)
        route = self._route(connection)
        request = types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": token})
        actor = {"id": 12, "role": "Cashier", "branch_id": 7}
        body = {"branch_id": 8, "table": "items", "after_id": 0, "limit": 10, "columns": ["item_name"]}
        with self.assertRaises(_HTTPException) as branch_error:
            route(body, request, actor, connection)
        self.assertEqual(branch_error.exception.status_code, 403)
        body.update(branch_id=7, table="users; DROP TABLE invoices")
        with self.assertRaises(_HTTPException) as table_error:
            route(body, request, actor, connection)
        self.assertEqual(table_error.exception.status_code, 400)
        self.assertIsNone(connection.query)


class _DeviceRegistrationConnection:
    def __init__(self, device_id):
        self.device_id = device_id
        self.token_hash = None
        self.commits = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if q.startswith(("create ", "alter ")):
            return _CompareCursor()
        if q.startswith("alter table branch_devices add column"):
            return _CompareCursor()
        if q.startswith("select id from branches"):
            return _CompareCursor([(7,)] if params == (7,) else [])
        if q.startswith("select branch_id,device_number,is_active from branch_devices"):
            return _CompareCursor([(7, "1", True)] if params == (self.device_id,) else [])
        if q.startswith("update branch_devices set token_hash="):
            self.token_hash = params[0]
            return _CompareCursor([(self.device_id,)])
        raise AssertionError("Unexpected SQL in device registration test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class DeviceRegistrationCredentialTests(unittest.TestCase):
    def test_admin_registration_returns_raw_token_once_and_stores_only_hash(self):
        from sherif_admin_api import install_admin_routes
        device_id = str(uuid.uuid4())
        connection = _DeviceRegistrationConnection(device_id)
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            actor = {"id": 12, "role": "Super_Admin", "tenant_id": str(uuid.UUID(int=1))}
            install_admin_routes(app, lambda: connection, lambda _request: actor)
            result = app.routes["/admin/devices"]({"device_id": device_id, "branch_id": 7,
                "device_number": "01", "is_active": True, "resume_existing": True, "device_name": "Test"}, actor, connection)
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous
        self.assertTrue(result["active"])
        self.assertEqual(result["device_number"], "1")
        self.assertEqual(connection.token_hash, hashlib.sha256(result["device_token"].encode("ascii")).hexdigest())
        self.assertNotEqual(connection.token_hash, result["device_token"])
        self.assertEqual(connection.commits, 2)  # Schema initialization and credential issue.


class _ReservedDeviceConnection:
    def __init__(self):
        self.row = None
        self.commits = 0

    def execute(self, sql, params=()):
        q = " ".join(sql.lower().split())
        if q.startswith(("create ", "alter ")):
            return _CompareCursor()
        if q.startswith("select id from branches"):
            return _CompareCursor([(7,)] if params == (7,) else [])
        if q.startswith("select branch_id,device_number,token_hash,is_active from branch_devices"):
            if self.row and params == (self.row["device_id"],):
                return _CompareCursor([(self.row["branch_id"], self.row["device_number"],
                                        self.row["token_hash"], self.row["is_active"])])
            return _CompareCursor([])
        if q.startswith("select branch_id,device_number,is_active from branch_devices"):
            if self.row and params == (self.row["device_id"],):
                return _CompareCursor([(self.row["branch_id"], self.row["device_number"], self.row["is_active"])])
            return _CompareCursor([])
        if q.startswith("insert into branch_devices"):
            device, branch, number, name = params
            self.row = {"device_id": device, "branch_id": branch, "device_number": number,
                        "device_name": name, "token_hash": None, "is_active": True}
            return _CompareCursor()
        if q.startswith("update branch_devices set token_hash="):
            self.row["token_hash"] = params[0]
            return _CompareCursor([(self.row["device_id"],)])
        raise AssertionError("Unexpected SQL in reserved device test: " + q)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass

    def close(self):
        pass


class ReservedDeviceEnrollmentTests(unittest.TestCase):
    def test_reserve_then_issue_device_credential_once(self):
        from sherif_admin_api import install_admin_routes
        device_id = str(uuid.uuid4())
        connection = _ReservedDeviceConnection()
        actor = {"id": 12, "role": "Super_Admin", "tenant_id": str(uuid.UUID(int=1))}
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_admin_routes(app, lambda: connection, lambda _request: actor)
            reservation = app.routes["/admin/devices/reserve"](
                {"device_id": device_id, "branch_id": 7, "device_number": "02", "device_name": "POS 2"},
                actor, connection)
            duplicate = app.routes["/admin/devices/reserve"](
                {"device_id": device_id, "branch_id": 7, "device_number": "2"}, actor, connection)
            self.assertTrue(reservation["reserved"])
            self.assertFalse(reservation["duplicate"])
            self.assertTrue(duplicate["duplicate"])
            self.assertNotIn("device_token", reservation)
            self.assertIsNone(connection.row["token_hash"])
            issued = app.routes["/admin/devices"]({"device_id": device_id, "branch_id": 7,
                "device_number": "2", "complete_registration": True}, actor, connection)
            self.assertTrue(issued["registered"])
            self.assertEqual(connection.row["token_hash"],
                hashlib.sha256(issued["device_token"].encode("ascii")).hexdigest())
            self.assertNotEqual(connection.row["token_hash"], issued["device_token"])
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_registration_state_is_confirmed_with_device_credential(self):
        from sherif_admin_api import install_admin_routes
        from sherif_device_auth import issue_device_token
        device_id = str(uuid.uuid4())
        token, digest = issue_device_token()

        class StateConnection:
            commits = 0
            device_queries = 0

            def execute(self, sql, params=()):
                q = " ".join(sql.lower().split())
                if q.startswith(("create ", "alter ")):
                    return _CompareCursor()
                if q.startswith("select branch_id,is_active,token_hash from branch_devices"):
                    self.device_queries += 1
                    return _CompareCursor([(7, True, digest)] if params == (device_id,) else [])
                if q.startswith("select device_number,is_active from branch_devices"):
                    return _CompareCursor([("1", True)] if params == (device_id, 7) else [])
                raise AssertionError("Unexpected SQL in registration state test: " + q)

            def commit(self):
                self.commits += 1

            def rollback(self):
                pass

            def close(self):
                pass

        connection = StateConnection()
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_admin_routes(app, lambda: connection, lambda _request: {})
            endpoint = app.routes["/devices/registration-state"]
            result = endpoint(types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": token}), connection)
            self.assertEqual(result, {"device_id": device_id, "branch_id": 7, "device_number": "1", "is_active": True})
            with self.assertRaises(_HTTPException) as caught:
                endpoint(types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": "z" * 48}), connection)
            self.assertEqual(caught.exception.status_code, 403)
            self.assertEqual(caught.exception.detail["device_id"], device_id)

            class DatabaseFailure(StateConnection):
                def execute(self, sql, params=()):
                    q = " ".join(sql.lower().split())
                    if q.startswith(("create ", "alter ")):
                        return _CompareCursor()
                    if q.startswith("select branch_id,is_active,token_hash from branch_devices"):
                        self.device_queries += 1
                        return _CompareCursor([(7, True, digest)])
                    raise RuntimeError("database unavailable")

            with self.assertRaises(_HTTPException) as unavailable:
                endpoint(types.SimpleNamespace(headers={"x-device-id": device_id, "x-device-token": token}), DatabaseFailure())
            self.assertEqual(unavailable.exception.status_code, 503)
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous


class InvoiceContractTests(unittest.TestCase):
    def setUp(self):
        self.body = {
            "sync_generation": str(uuid.uuid4()),
            "offline_uuid": str(uuid.uuid4()),
            "branch_id": 7,
            "user_id": 12,
            "customer_name": "زبون نقدي",
            "customer_phone": "",
            "total_amount": 25.0,
            "payment_method": "كاش",
            "notes": json.dumps({"items": [{"id": 31, "qty": 2}], "final_total": 25.0}),
            "invoice_number": "B07-D01-000001-device",
            "shift_status": "1",
        }

    def test_existing_offline_store_payload_normalizes_stable_identity_and_lines(self):
        parsed = parse_invoice_payload(self.body)
        self.assertEqual(parsed["branch_id"], 7)
        self.assertEqual(parsed["quantities"][31], 2)
        self.assertEqual(parsed["offline_uuid"], self.body["offline_uuid"])

    def test_payload_hash_is_stable_when_object_key_order_changes(self):
        parsed = parse_invoice_payload(self.body)
        reordered = dict(reversed(list(self.body.items())))
        self.assertEqual(parsed["payload_hash"], parse_invoice_payload(reordered)["payload_hash"])

    def test_rejects_invalid_identity_quantity_and_mismatched_total(self):
        for change in (
            {"branch_id": "7"},
            {"notes": json.dumps({"items": [{"id": 31, "qty": 0}]})},
            {"notes": json.dumps({"items": [{"id": 31, "qty": 2}], "final_total": 24})},
        ):
            with self.subTest(change=change):
                body = dict(self.body, **change)
                with self.assertRaises(SyncPayloadError):
                    parse_invoice_payload(body)

    def test_rejects_virtual_pos_invoice(self):
        body = dict(self.body, notes=json.dumps({"_non_financial": True, "items": [{"id": 31, "qty": 2}]}))
        with self.assertRaises(SyncPayloadError):
            parse_invoice_payload(body)

    def test_accepts_valid_non_stock_only_invoice_without_stock_mutation(self):
        body = dict(self.body, notes=json.dumps({"items": [{"id": 99999, "qty": 1}], "final_total": 25.0}))
        self.assertEqual(parse_invoice_payload(body)["quantities"], {})

    def test_offline_enrollment_exports_only_supported_verifier_components(self):
        stored = "pbkdf2_sha256$310000$" + "11" * 16 + "$" + "22" * 32
        self.assertEqual(parse_offline_auth_hash(stored), {
            "scheme": "pbkdf2_sha256", "iterations": 310000,
            "salt": "11" * 16, "verifier": "22" * 32,
        })
        self.assertIsNone(parse_offline_auth_hash("plaintext-password"))

    def _invoice_route(self, connection):
        from sherif_sync_api import install_sync_routes
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous = sys.modules.get("fastapi")
        sys.modules["fastapi"] = fake_fastapi
        try:
            app = _FakeApp()
            install_sync_routes(app, lambda: connection,
                                lambda _request: {"id": 12, "role": "Cashier", "branch_id": "7"},
                                lambda: str(uuid.UUID(int=1)))
            return app.routes["/sync/invoice"]
        finally:
            if previous is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous

    def test_invoice_retry_returns_same_receipt_without_second_stock_deduction(self):
        generation = str(uuid.uuid4())
        self.body["sync_generation"] = generation
        self.body["notes"] = json.dumps({"items": [{"id": 31, "qty": 6}], "final_total": 25.0})
        connection = _MemoryConnection(generation)
        route = self._invoice_route(connection)
        actor = {"id": 12, "role": "Cashier", "branch_id": 7}
        first = route(self.body, actor, connection)
        after_first = copy.deepcopy(connection.state)
        second = route(self.body, actor, connection)
        self.assertFalse(first["duplicate"])
        self.assertTrue(second["duplicate"])
        self.assertEqual(first["remote_invoice_id"], second["remote_invoice_id"])
        self.assertEqual(connection.state["item_qty"], after_first["item_qty"])
        self.assertEqual(connection.state["batches"], after_first["batches"])
        self.assertEqual(len(connection.state["invoices"]), 1)

    def test_credit_customer_conflict_rolls_back_invoice_and_inventory_together(self):
        generation = str(uuid.uuid4())
        self.body["sync_generation"] = generation
        self.body["payment_method"] = "آجل (على الحساب)"
        self.body["notes"] = json.dumps({"items": [{"id": 31, "qty": 2}], "final_total": 25.0, "customer_id": 99})
        connection = _MemoryConnection(generation)
        route = self._invoice_route(connection)
        actor = {"id": 12, "role": "Cashier", "branch_id": 7}
        with self.assertRaises(_HTTPException) as caught:
            route(self.body, actor, connection)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(connection.state["item_qty"][31], 10.0)
        self.assertEqual(connection.state["batches"], [(101, 4.0), (102, 3.0)])
        self.assertFalse(connection.state["invoices"])
        self.assertFalse(connection.state["receipts"])

    def test_sync_routes_are_mounted_by_existing_api_service_without_network(self):
        import importlib
        fake_fastapi = types.ModuleType("fastapi")
        fake_fastapi.Depends = lambda dependency: dependency
        fake_fastapi.FastAPI = _FakeApp
        fake_fastapi.HTTPException = _HTTPException
        fake_fastapi.Request = type("Request", (), {})
        previous_fastapi = sys.modules.get("fastapi")
        previous_service = sys.modules.pop("sherif_api_service", None)
        sys.modules["fastapi"] = fake_fastapi
        try:
            service = importlib.import_module("sherif_api_service")
            self.assertTrue({"/sync/branch-snapshot", "/sync/offline-users", "/sync/invoice", "/sync/invoice-reconcile",
                             "/sync/settlement-authority", "/sync/exception-settlement", "/sync/exception-targets",
                             "/sync/branch-resets", "/sync/branch-reset-ack",
                             "/device-history/cancellations", "/device-history/received",
                             "/documents/corrections/preview", "/documents/corrections/apply",
                             "/documents/corrections/cancel-pending",
                             "/admin/branch-reset/preview", "/admin/branch-reset/execute",
                             "/sync/erp", "/sync/erp-receipts/check"}.issubset(service.app.routes))
        finally:
            sys.modules.pop("sherif_api_service", None)
            if previous_service is not None:
                sys.modules["sherif_api_service"] = previous_service
            if previous_fastapi is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous_fastapi


class ERPOutboxContractTests(unittest.TestCase):
    def test_erp_payload_hash_is_canonical_and_sql_is_not_an_allowed_event(self):
        from sherif_erp_sync import ERP_TABLES, payload_hash
        body={"protocol":1,"transaction_uuid":str(uuid.uuid4()),"device_id":str(uuid.uuid4()),
              "actor_id":12,"sync_generation":str(uuid.uuid4()),"events":[{"table":"expenses","local_id":1}]}
        reordered=dict(reversed(list(body.items())))
        self.assertEqual(payload_hash(body),payload_hash(reordered))
        self.assertIn("expenses",ERP_TABLES)
        self.assertNotIn("users",ERP_TABLES)
        self.assertNotIn("sql",ERP_TABLES)


class ERPValueCompatibilityTests(unittest.TestCase):
    class _ColumnsConnection:
        def execute(self, sql, params=()):
            self.asserted = "information_schema.columns" in sql
            class Result:
                def fetchall(self):
                    return [(name,) for name in ("id", "customer_name", "phone", "marketing_consent")]
            return Result()

    def test_sqlite_customer_consent_maps_to_postgresql_boolean(self):
        from sherif_erp_sync import _resolve_image, ERPConflict
        conn = self._ColumnsConnection()
        cache, mappings = {}, {}
        for value, expected in ((0, False), (1, True), (False, False), (True, True), (None, None)):
            result = _resolve_image(conn, "tenant", "device", 7, "customers",
                                    {"id": 1, "customer_name": "Synthetic", "phone": "1",
                                     "marketing_consent": value}, {}, cache, mappings)
            self.assertIs(result["marketing_consent"], expected)
        with self.assertRaises(ERPConflict):
            _resolve_image(conn, "tenant", "device", 7, "customers",
                           {"id": 1, "customer_name": "Synthetic", "phone": "1",
                            "marketing_consent": 2}, {}, cache, mappings)

    def test_transfer_created_by_username_is_not_resolved_as_user_id(self):
        from sherif_erp_sync import _resolve_image
        class TransferColumns:
            def execute(self, sql, params=()):
                class Result:
                    def fetchall(self):
                        return [("id",), ("created_by",)]
                return Result()
        result = _resolve_image(TransferColumns(), "tenant", "device", 7, "transfer_logs",
                                {"id": 1, "created_by": "cashier-name"}, {}, {}, {})
        self.assertEqual(result["created_by"], "cashier-name")


class ERPSpecialScopeTests(unittest.TestCase):
    class _Connection:
        def __init__(self,table,columns,branches=(),items=(),vouchers=()):
            self.table=table;self.columns=columns;self.branches=set(branches);self.items=set(items);self.vouchers=dict(vouchers)
        def execute(self,sql,params=()):
            normalized=" ".join(sql.lower().split())
            if 'information_schema.columns' in normalized:rows=[(name,) for name in self.columns]
            elif normalized.startswith('select 1 from branches where id='):
                rows=[(1,)] if params[0] in self.branches else []
            elif normalized.startswith('select 1 from items where branch_id='):
                rows=[(1,)] if (params[0],params[1]) in self.items else []
            elif normalized.startswith('select branch_id from financial_vouchers where voucher_no='):
                value=self.vouchers.get(params[0]);rows=[(value,)] if value is not None else []
            else:raise AssertionError('Unexpected ERP scope query: '+normalized)
            class Result:
                def __init__(self,values):self.values=values
                def fetchone(self):return self.values[0] if self.values else None
                def fetchall(self):return list(self.values)
            return Result(rows)

    def test_damage_rows_require_authenticated_source_or_main_branch(self):
        from sherif_erp_sync import _assert_branch_scope,ERPConflict
        conn=self._Connection('damaged_stock',{'id','main_branch_id','source_branch_id','item_code'},branches={1,7,8})
        _assert_branch_scope(conn,'damaged_stock',{'main_branch_id':1,'source_branch_id':7},7,'Manager')
        with self.assertRaises(ERPConflict):
            _assert_branch_scope(conn,'damaged_stock',{'main_branch_id':1,'source_branch_id':8},7,'Manager')

    def test_barcode_rows_require_item_owned_by_authenticated_branch(self):
        from sherif_erp_sync import _assert_branch_scope,ERPConflict
        conn=self._Connection('item_barcodes',{'id','item_code','namespace','barcode','kind'},items={(7,'ITEM-41')})
        _assert_branch_scope(conn,'item_barcodes',{'item_code':'ITEM-41'},7,'Manager')
        with self.assertRaises(ERPConflict):
            _assert_branch_scope(conn,'item_barcodes',{'item_code':'OTHER'},7,'Manager')

    def test_unscoped_treasury_movement_requires_same_branch_voucher(self):
        from sherif_erp_sync import _assert_branch_scope,ERPConflict
        conn=self._Connection('treasury_movements',{'id','branch_id','voucher_no','treasury_id'},vouchers={'V-7':7,'V-8':8})
        _assert_branch_scope(conn,'treasury_movements',{'branch_id':None,'voucher_no':'V-7'},7,'Manager')
        with self.assertRaises(ERPConflict):
            _assert_branch_scope(conn,'treasury_movements',{'branch_id':None,'voucher_no':'V-8'},7,'Manager')
        with self.assertRaises(ERPConflict):
            _assert_branch_scope(conn,'treasury_movements',{'branch_id':None,'voucher_no':''},7,'Manager')


class DocumentCorrectionReceiptTests(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.conn=sqlite3.connect(":memory:")
        self.conn.row_factory=sqlite3.Row
        self.conn.executescript("""
            CREATE TABLE local_meta(key TEXT PRIMARY KEY,value TEXT);
            CREATE TABLE invoices(id INTEGER PRIMARY KEY AUTOINCREMENT,branch_id INTEGER,user_id INTEGER,customer_name TEXT,customer_phone TEXT,total_amount REAL,payment_method TEXT,notes TEXT,shift_status TEXT,created_at TEXT,sold_at TEXT,offline_uuid TEXT UNIQUE,sync_status TEXT,remote_invoice_id INTEGER,source_device_id TEXT,invoice_number TEXT,shift_uuid TEXT);
            CREATE TABLE items(id INTEGER PRIMARY KEY,branch_id INTEGER,item_code TEXT,item_name TEXT,quantity REAL,avg_cost REAL);
            CREATE TABLE erp_id_map(table_name TEXT,local_id INTEGER,remote_id INTEGER,PRIMARY KEY(table_name,local_id),UNIQUE(table_name,remote_id));
            CREATE TABLE stock_adjustments(id INTEGER PRIMARY KEY,branch_id INTEGER,item_id INTEGER,item_name TEXT,quantity REAL,adjustment_type TEXT,loss_or_gain_value REAL,notes TEXT);
            CREATE TABLE inventory_batches(id INTEGER PRIMARY KEY,item_id INTEGER,branch_id INTEGER,quantity REAL,remaining_quantity REAL,expiry_date TEXT,unit_cost REAL,source_type TEXT);
            CREATE TABLE treasuries(id INTEGER PRIMARY KEY,treasury_type TEXT,treasury_name TEXT,branch_id INTEGER,is_active INTEGER);
            CREATE TABLE treasury_movements(id INTEGER PRIMARY KEY,treasury_id INTEGER,movement_type TEXT,amount REAL,voucher_no TEXT,description TEXT,user_id INTEGER,branch_id INTEGER,payment_method TEXT,movement_date TEXT,source_type TEXT,source_ref TEXT);
        """)
        self.conn.execute("INSERT INTO invoices(branch_id,invoice_number,total_amount,offline_uuid) VALUES(7,'S-1',100,'orig-u')")
        self.conn.execute("INSERT INTO items VALUES(3,7,'A1','Item A',8,2.5)")
        self.conn.execute("INSERT INTO erp_id_map VALUES('items',3,31)")
        self.conn.execute("INSERT INTO treasuries VALUES(5,'branch','Cash',7,1)")
        self.conn.execute("INSERT INTO erp_id_map VALUES('treasuries',5,90)")

    def tearDown(self):
        self.conn.close()

    @staticmethod
    def _record(n,quantity,refund):
        credit_uuid=f"credit-{n}"; correction_uuid=f"correction-{n}"
        notes={"_administrative_reversal":True,"reversal_of_uuid":"orig-u","correction_uuid":correction_uuid,
               "refund_treasury_id":90,"refund_treasury_name":"Cash","refund_treasury_type":"branch",
               "refund_amount":refund,"items":[{"id":31,"code":"A1","name":"Item A","qty":-quantity,
               "price":5,"total":-refund,"unit_cost":2.5}]}
        return {"offline_uuid":"orig-u","invoice_id":1,"invoice_number":"S-1","original_total":"100",
                "credit_invoice_id":10+n,"credit_uuid":credit_uuid,"correction_uuid":correction_uuid,
                "credit":{"branch_id":7,"source_device_id":"dev","notes":json.dumps(notes),"total_amount":-refund,
                "user_id":1,"customer_name":"","customer_phone":"","payment_method":"كاش","shift_status":"Z_Closed",
                "created_at":"2026-12-09","sold_at":"2026-12-09","invoice_number":f"R-{n}","shift_uuid":None}}

    def test_multiple_partial_returns_apply_stock_and_treasury_once_per_credit(self):
        from views.invoice_cancellation_client import apply_page
        page={"device_id":"dev","branch_id":7,"generation":"g1",
              "records":[self._record(1,1,5),self._record(2,2,10)],"next_after":12}
        self.assertEqual(apply_page(self.conn,page,"dev",7,"g1"),{"applied":2,"deferred":0})
        self.assertEqual(self.conn.execute("SELECT quantity FROM items WHERE id=3").fetchone()[0],11)
        self.assertEqual(self.conn.execute("SELECT COUNT(*),SUM(amount) FROM treasury_movements").fetchone()[0],2)
        self.assertEqual(self.conn.execute("SELECT SUM(amount) FROM treasury_movements").fetchone()[0],-15)
        self.assertEqual(apply_page(self.conn,page,"dev",7,"g1"),{"applied":0,"deferred":0})
        self.assertEqual(self.conn.execute("SELECT quantity FROM items WHERE id=3").fetchone()[0],11)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM treasury_movements").fetchone()[0],2)

    def test_unmapped_return_item_is_deferred_without_partial_write(self):
        from views.invoice_cancellation_client import apply_page
        record=self._record(3,1,5)
        details=json.loads(record["credit"]["notes"]);details["items"][0]["id"]=9991;details["items"][0]["code"]="MISSING"
        record["credit"]["notes"]=json.dumps(details)
        page={"device_id":"dev","branch_id":7,"generation":"g1","records":[record],"next_after":13}
        self.assertEqual(apply_page(self.conn,page,"dev",7,"g1"),{"applied":0,"deferred":1})
        self.assertEqual(self.conn.execute("SELECT quantity FROM items WHERE id=3").fetchone()[0],8)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM treasury_movements").fetchone()[0],0)
        self.assertIsNone(self.conn.execute("SELECT 1 FROM invoices WHERE offline_uuid='credit-3'").fetchone())


if __name__ == "__main__":
    unittest.main()

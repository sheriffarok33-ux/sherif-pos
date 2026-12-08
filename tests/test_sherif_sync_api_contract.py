import json
import copy
import sys
import types
import unittest
import uuid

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
            self.assertTrue({"/sync/branch-snapshot", "/sync/offline-users", "/sync/invoice", "/sync/invoice-reconcile"}.issubset(service.app.routes))
        finally:
            sys.modules.pop("sherif_api_service", None)
            if previous_service is not None:
                sys.modules["sherif_api_service"] = previous_service
            if previous_fastapi is None:
                sys.modules.pop("fastapi", None)
            else:
                sys.modules["fastapi"] = previous_fastapi


if __name__ == "__main__":
    unittest.main()

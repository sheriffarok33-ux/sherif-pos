"""Tenant-scoped reference snapshot and idempotent invoice sync API.

The contract intentionally targets SHERIF's existing numeric branch/user/item
tables used by Windows SQLite sync. A UUID-only Cloud identity is rejected
until an explicit numeric identity mapping exists; IDs are never guessed.
"""
import hashlib
import json
import uuid
from decimal import Decimal, InvalidOperation


class SyncPayloadError(ValueError):
    pass


def _positive_int(value, field):
    if type(value) is not int or value <= 0:
        raise SyncPayloadError(f"Invalid {field}")
    return value


def parse_invoice_payload(body):
    """Validate and normalize the existing offline_store /sync/invoice body."""
    if not isinstance(body, dict):
        raise SyncPayloadError("Invalid invoice")
    try:
        operation_id = str(uuid.UUID(str(body.get("offline_uuid"))))
        generation = str(uuid.UUID(str(body.get("sync_generation"))))
    except (ValueError, TypeError, AttributeError):
        raise SyncPayloadError("Invalid invoice identity") from None
    branch_id = _positive_int(body.get("branch_id"), "branch")
    user_id = _positive_int(body.get("user_id"), "user")
    try:
        total = Decimal(str(body.get("total_amount")))
    except (InvalidOperation, TypeError, ValueError):
        raise SyncPayloadError("Invalid invoice total") from None
    if not total.is_finite() or total < 0 or total > Decimal("1000000000000"):
        raise SyncPayloadError("Invalid invoice total")
    try:
        notes = body.get("notes")
        notes = json.loads(notes) if isinstance(notes, str) else notes
    except (ValueError, TypeError):
        raise SyncPayloadError("Invalid invoice details") from None
    if not isinstance(notes, dict) or notes.get("_non_financial"):
        raise SyncPayloadError("Invalid financial invoice details")
    lines = notes.get("items")
    if not isinstance(lines, list) or not lines or len(lines) > 500:
        raise SyncPayloadError("Invalid invoice lines")
    quantities = {}
    for line in lines:
        if not isinstance(line, dict):
            raise SyncPayloadError("Invalid invoice line")
        item_id = line.get("id")
        if item_id == 99999:
            continue
        item_id = _positive_int(item_id, "item")
        try:
            qty = Decimal(str(line.get("qty")))
        except (InvalidOperation, TypeError, ValueError):
            raise SyncPayloadError("Invalid item quantity") from None
        if not qty.is_finite() or qty <= 0 or qty > Decimal("1000000000"):
            raise SyncPayloadError("Invalid item quantity")
        quantities[item_id] = quantities.get(item_id, Decimal(0)) + qty
    if "final_total" in notes:
        try:
            final_total = Decimal(str(notes["final_total"]))
        except (InvalidOperation, TypeError, ValueError):
            raise SyncPayloadError("Invalid invoice details total") from None
        if not final_total.is_finite() or abs(final_total - total) > Decimal("0.01"):
            raise SyncPayloadError("Invoice totals do not match")
    customer_id = notes.get("customer_id")
    if customer_id is not None:
        customer_id = _positive_int(customer_id, "customer")
    invoice_number = str(body.get("invoice_number") or "").strip()
    if not invoice_number or len(invoice_number) > 120:
        raise SyncPayloadError("Invalid invoice number")
    payment_method = str(body.get("payment_method") or "").strip()
    if not payment_method or len(payment_method) > 80:
        raise SyncPayloadError("Invalid payment method")
    canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    if len(canonical.encode("utf-8")) > 1_000_000:
        raise SyncPayloadError("Invoice payload too large")
    return {
        "offline_uuid": operation_id,
        "sync_generation": generation,
        "branch_id": branch_id,
        "user_id": user_id,
        "total": total,
        "notes": notes,
        "quantities": quantities,
        "customer_id": customer_id,
        "invoice_number": invoice_number,
        "payment_method": payment_method,
        "customer_name": str(body.get("customer_name") or "زبون نقدي")[:120],
        "customer_phone": str(body.get("customer_phone") or "")[:40],
        "shift_status": str(body.get("shift_status") or "open")[:80],
        "shift_uuid": str(body.get("shift_uuid") or "")[:80],
        "source_device_id": str(body.get("source_device_id") or "")[:80],
        "created_at": str(body.get("created_at") or "")[:80] or None,
        "sold_at": str(body.get("sold_at") or "")[:80] or None,
        "payload_hash": hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
    }


def parse_offline_auth_hash(stored):
    """Return only the supported PBKDF2 verifier components from stored hashes."""
    try:
        scheme, rounds, salt, verifier = str(stored or "").split("$")
        rounds = int(rounds)
        salt_bytes, verifier_bytes = bytes.fromhex(salt), bytes.fromhex(verifier)
        if scheme != "pbkdf2_sha256" or not 100_000 <= rounds <= 2_000_000 or len(salt_bytes) != 16 or len(verifier_bytes) != 32:
            return None
        return {"scheme": scheme, "iterations": rounds, "salt": salt, "verifier": verifier}
    except (ValueError, TypeError):
        return None


def install_sync_routes(app, connection_factory, actor_resolver, tenant_resolver):
    """Mount the existing client's snapshot, invoice upload and recovery routes."""
    import threading
    from fastapi import Depends, HTTPException, Request

    schema_lock = threading.Lock()
    schema_ready = False
    settlement_schema_lock = threading.Lock()
    settlement_schema_ready = False
    reset_schema_lock = threading.Lock()
    reset_schema_ready = False
    erp_schema_lock = threading.Lock()
    erp_schema_ready = False
    history_schema_lock = threading.Lock()
    history_schema_ready = False
    correction_schema_lock = threading.Lock()
    correction_schema_ready = False

    def db_dep():
        conn = connection_factory()
        try:
            yield conn
        finally:
            conn.close()

    def actor_dep(request: Request):
        actor = actor_resolver(request)
        try:
            branch = int(actor.get("branch_id"))
            actor["id"] = int(actor.get("id"))
        except (TypeError, ValueError, AttributeError):
            raise HTTPException(403, "Numeric SHERIF branch identity required") from None
        if branch <= 0 or actor["id"] <= 0:
            raise HTTPException(403, "Branch identity unavailable")
        if actor.get("role") not in {"Super_Admin", "Admin", "Manager", "Supervisor", "Cashier"}:
            raise HTTPException(403, "Role is not authorized for branch sync")
        actor["branch_id"] = branch
        return actor

    def tenant_id():
        try:
            return str(uuid.UUID(str(tenant_resolver())))
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(503, "Tenant configuration unavailable") from None

    def ensure_schema(conn):
        nonlocal schema_ready
        if schema_ready:
            return
        with schema_lock:
            if schema_ready:
                return
            try:
                if not conn.execute("SELECT to_regclass('invoices')").fetchone()[0]:
                    raise HTTPException(503, "SHERIF business schema is not initialized")
                conn.execute("""CREATE TABLE IF NOT EXISTS sherif_sync_branch_state(
                    tenant_id UUID NOT NULL, branch_id INTEGER NOT NULL, generation UUID NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(), PRIMARY KEY(tenant_id,branch_id))""")
                conn.execute("""CREATE TABLE IF NOT EXISTS sherif_sync_invoice_receipts(
                    tenant_id UUID NOT NULL, offline_uuid UUID NOT NULL, payload_hash CHAR(64) NOT NULL,
                    branch_id INTEGER NOT NULL, sync_generation UUID NOT NULL, remote_invoice_id BIGINT NOT NULL,
                    invoice_number TEXT NOT NULL, total_amount NUMERIC NOT NULL,
                    accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY(tenant_id,offline_uuid), UNIQUE(tenant_id,remote_invoice_id))""")
                conn.execute("""CREATE TABLE IF NOT EXISTS sherif_sync_shift_receipts(
                    tenant_id UUID NOT NULL, branch_id INTEGER NOT NULL, shift_date DATE NOT NULL,
                    shift_number INTEGER NOT NULL, shift_uuid UUID, device_id TEXT NOT NULL DEFAULT '',
                    sync_generation UUID NOT NULL, invoice_count INTEGER NOT NULL,
                    invoice_total NUMERIC NOT NULL, invoice_ids_hash CHAR(64) NOT NULL,
                    accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY(tenant_id,branch_id,shift_date,shift_number), UNIQUE(tenant_id,shift_uuid))""")
                conn.execute("""CREATE TABLE IF NOT EXISTS sherif_sync_invoice_number_counters(
                    tenant_id UUID NOT NULL, branch_id INTEGER NOT NULL, number_format TEXT NOT NULL,
                    prefix TEXT NOT NULL, next_value BIGINT NOT NULL,
                    PRIMARY KEY(tenant_id,branch_id,number_format,prefix))""")
                conn.execute("""CREATE TABLE IF NOT EXISTS sherif_sync_invoice_number_ranges(
                    tenant_id UUID NOT NULL, branch_id INTEGER NOT NULL, device_id UUID NOT NULL,
                    request_uuid UUID NOT NULL, sync_generation UUID NOT NULL,
                    number_format TEXT NOT NULL, prefix TEXT NOT NULL,
                    range_start BIGINT NOT NULL, range_end BIGINT NOT NULL,
                    accepted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY(tenant_id,device_id,request_uuid))""")
                conn.execute("""CREATE TABLE IF NOT EXISTS branch_device_heartbeats(
                    device_id UUID NOT NULL, branch_id INTEGER NOT NULL,
                    pending_invoices INTEGER NOT NULL, pending_operations INTEGER NOT NULL,
                    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY(device_id,branch_id))""")
                for column, sql_type in (
                    ("offline_uuid", "UUID"), ("invoice_number", "TEXT"), ("shift_uuid", "TEXT"),
                    ("source_device_id", "TEXT"), ("sold_at", "TIMESTAMP"), ("sync_generation", "UUID"),
                ):
                    conn.execute(f"ALTER TABLE invoices ADD COLUMN IF NOT EXISTS {column} {sql_type}")
                conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_sherif_invoice_offline_uuid ON invoices(offline_uuid) WHERE offline_uuid IS NOT NULL")
                conn.commit()
                schema_ready = True
            except HTTPException:
                conn.rollback()
                raise
            except Exception:
                conn.rollback()
                raise HTTPException(503, "SHERIF synchronization schema unavailable") from None

    def ensure_settlement_schema(conn):
        nonlocal settlement_schema_ready
        if settlement_schema_ready:
            return
        with settlement_schema_lock:
            if settlement_schema_ready:
                return
            try:
                from control_services import ensure_governance_schema
                ensure_governance_schema(conn)
                conn.commit()
                settlement_schema_ready = True
            except Exception:
                conn.rollback()
                raise HTTPException(503, "Settlement schema unavailable") from None

    def ensure_reset_schema(conn):
        nonlocal reset_schema_ready
        if reset_schema_ready:
            return
        with reset_schema_lock:
            if reset_schema_ready:
                return
            try:
                from views.branch_reset_service import ensure_schema as ensure_branch_reset_schema
                ensure_branch_reset_schema(conn)
                conn.commit()
                reset_schema_ready = True
            except Exception:
                conn.rollback()
                raise HTTPException(503, "Branch reset schema unavailable") from None

    def ensure_erp_schema(conn):
        nonlocal erp_schema_ready
        if erp_schema_ready:
            return
        with erp_schema_lock:
            if erp_schema_ready:
                return
            try:
                from sherif_erp_sync import ensure_schema as ensure_erp_sync_schema
                ensure_erp_sync_schema(conn)
                erp_schema_ready = True
            except Exception:
                conn.rollback()
                raise HTTPException(503, "ERP synchronization schema unavailable") from None

    def ensure_history_schema(conn):
        nonlocal history_schema_ready
        if history_schema_ready:
            return
        with history_schema_lock:
            if history_schema_ready:
                return
            try:
                from sherif_device_history import ensure_schema as install_history_schema
                install_history_schema(conn)
                history_schema_ready = True
            except Exception:
                conn.rollback()
                raise HTTPException(503, "Device history schema unavailable") from None

    def ensure_correction_schema(conn):
        nonlocal correction_schema_ready
        if correction_schema_ready:
            return
        with correction_schema_lock:
            if correction_schema_ready:
                return
            try:
                from sherif_document_corrections import ensure_schema as install_correction_schema
                install_correction_schema(conn)
                conn.commit()
                correction_schema_ready = True
            except Exception:
                conn.rollback()
                raise HTTPException(503, "Document correction schema unavailable") from None

    def _dict_rows(cursor, rows):
        names = [getattr(column, "name", column[0]) for column in cursor.description]
        return [dict(zip(names, row)) for row in rows]

    def _snapshot_rows(conn, sql, params):
        cursor = conn.execute(sql, params)
        return _dict_rows(cursor, cursor.fetchall())

    def require_branch(conn, branch_id):
        branch = conn.execute("SELECT id,branch_name,branch_type,location,is_active FROM branches WHERE id=%s", (branch_id,)).fetchone()
        if not branch:
            raise HTTPException(404, "Branch not found")
        if not bool(branch[4]):
            raise HTTPException(409, "Branch is inactive")

    @app.get("/sync/offline-users")
    def offline_users(branch_id: int, actor=Depends(actor_dep), conn=Depends(db_dep)):
        if branch_id != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        try:
            require_branch(conn, branch_id)
            rows = conn.execute("""SELECT id,username,password,role,branch_id,is_active,phone,allowed_branches,custom_permissions
                FROM users WHERE branch_id=%s AND role='Cashier' ORDER BY id""", (branch_id,)).fetchall()
            users = []
            for row in rows:
                is_active = bool(row[5])
                auth = parse_offline_auth_hash(row[2]) if is_active else None
                if is_active and auth is None:
                    raise HTTPException(409, "Cashier password must use the supported password hash before offline enrollment")
                user = {"id": int(row[0]), "username": row[1], "role": row[3], "branch_id": int(row[4]),
                        "is_active": is_active, "phone": row[6] or "", "allowed_branches": row[7] or "",
                        "custom_permissions": row[8] or ""}
                users.append(dict(user, offline_auth=auth))
            conn.commit()
            return {"protocol": 2, "branch_id": branch_id, "users": users}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Offline user list unavailable") from None

    @app.get("/sync/branch-snapshot")
    def branch_snapshot(actor=Depends(actor_dep), conn=Depends(db_dep)):
        ensure_schema(conn)
        ensure_reset_schema(conn)
        branch = actor["branch_id"]
        require_branch(conn, branch)
        tenant = tenant_id()
        conn.execute("INSERT INTO sherif_sync_branch_state(tenant_id,branch_id,generation) VALUES(%s,%s,%s) ON CONFLICT(tenant_id,branch_id) DO NOTHING", (tenant, branch, str(uuid.uuid4())))
        generation = conn.execute("SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s", (tenant, branch)).fetchone()[0]
        from views.branch_reset_service import head as branch_reset_head
        reset_head = branch_reset_head(conn, branch)
        try:
            branches = _snapshot_rows(conn, "SELECT id,branch_name,branch_type,location,is_active FROM branches WHERE id=%s", (branch,))
            items = _snapshot_rows(conn, "SELECT * FROM items WHERE branch_id=%s ORDER BY id", (branch,))
            batches = _snapshot_rows(conn, "SELECT * FROM inventory_batches WHERE branch_id=%s ORDER BY id", (branch,))
            transfers = _snapshot_rows(conn, "SELECT * FROM transfer_logs WHERE to_branch_id=%s ORDER BY id", (branch,))
            conn.commit()
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Branch reference data unavailable") from None
        return {"protocol": 2, "sync_generation": str(generation), "branch_reset_head": reset_head, "branches": branches,
                "items": items, "batches": batches, "transfers": transfers}

    @app.post("/sync/items/compare")
    def compare_items(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Return the requested branch's current item values for read-only review."""
        requested = body.get("item_ids") if isinstance(body, dict) else None
        if not isinstance(requested, list) or len(requested) > 500 or any(type(item_id) is not int or item_id <= 0 for item_id in requested):
            raise HTTPException(400, "Invalid item comparison request")
        item_ids = sorted(set(requested))
        branch_id = actor["branch_id"]
        try:
            require_branch(conn, branch_id)
            if not item_ids:
                conn.commit()
                return {"branch_id": branch_id, "items": []}
            items = _snapshot_rows(conn, """SELECT id,branch_id,item_name,quantity,buy_price,sale_price,avg_cost
                FROM items WHERE branch_id=%s AND id = ANY(%s) ORDER BY id""", (branch_id, item_ids))
            conn.commit()
            return {"branch_id": branch_id, "items": items}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Item comparison unavailable") from None

    @app.post("/sync/content-reconciliation/page")
    def content_reconciliation_page(body: dict, request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Read-only, branch-scoped keyset page used to compare current business projections."""
        tables = {
            "invoices", "items", "inventory_batches", "purchases", "purchase_items", "suppliers",
            "customers", "expenses", "revenues", "stock_adjustments", "production_logs",
            "transfer_logs", "transfer_safety_log", "financial_vouchers", "treasury_movements",
            "supplier_payments", "employees", "employee_financial_transactions", "document_registry",
            "damaged_stock", "shift_closures", "shift_settlement_adjustments", "users",
            "user_branch_permissions",
        }
        try:
            branch_id = _positive_int(body.get("branch_id"), "branch")
            table = body.get("table")
            after_id = body.get("after_id")
            limit = body.get("limit")
            requested = body.get("columns")
            if (table not in tables or type(after_id) is not int or after_id < 0
                    or type(limit) is not int or not 1 <= limit <= 100
                    or not isinstance(requested, list) or len(requested) > 128
                    or any(not isinstance(name, str) or not name.isidentifier() for name in requested)
                    or len(set(requested)) != len(requested)):
                raise SyncPayloadError("Invalid reconciliation page")
        except (SyncPayloadError, TypeError, ValueError):
            raise HTTPException(400, "Invalid reconciliation page") from None
        if branch_id != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        from sherif_device_auth import authenticate_device
        try:
            device = authenticate_device(conn, request.headers, branch_id)
        except ValueError:
            raise HTTPException(403, "Enrolled device credential required") from None
        ensure_schema(conn)
        try:
            require_branch(conn, branch_id)
            column_rows = conn.execute("""SELECT column_name FROM information_schema.columns
                WHERE table_schema=current_schema() AND table_name=%s ORDER BY ordinal_position""",
                (table,)).fetchall()
            available = {str(row[0]) for row in column_rows}
            if "id" not in available:
                conn.commit()
                return {"read_only": True, "state": "table_unavailable", "table": table,
                        "branch_id": branch_id, "device_id": device["device_id"]}
            from control_services import reconciliation_columns, reconciliation_digest
            safe = set(reconciliation_columns(available))
            fields = sorted(set(requested) & safe)
            missing = sorted(set(requested) - safe)
            identity_fields = ("offline_uuid", "invoice_number") if table == "invoices" else ()
            identity_fields = tuple(name for name in identity_fields if name in available)
            selected = ["id"] + fields + [name for name in identity_fields if name not in fields]
            predicates = []
            params = []
            if "branch_id" in available:
                predicates.append('"branch_id"=%s')
                params.append(branch_id)
            elif {"from_branch_id", "to_branch_id"} <= available:
                predicates.append('("from_branch_id"=%s OR "to_branch_id"=%s)')
                params.extend((branch_id, branch_id))
            elif table == "purchase_items" and "purchase_id" in available:
                predicates.append('EXISTS(SELECT 1 FROM purchases p WHERE p.id="purchase_items".purchase_id AND p.branch_id=%s)')
                params.append(branch_id)
            else:
                conn.commit()
                return {"read_only": True, "state": "unsupported_scope", "table": table,
                        "branch_id": branch_id, "device_id": device["device_id"]}
            predicates.append('"id">%s')
            params.append(after_id)
            query = ('SELECT ' + ','.join('"' + name + '"' for name in selected)
                     + ' FROM "' + table + '" WHERE ' + ' AND '.join(predicates)
                     + ' ORDER BY "id" LIMIT %s')
            params.append(limit + 1)
            rows = conn.execute(query, tuple(params)).fetchall()
            complete = len(rows) <= limit
            rows = rows[:limit]
            proofs = []
            for row in rows:
                values = dict(zip(selected, row))
                image = {name: values.get(name) for name in fields}
                identity = {name: values.get(name) for name in identity_fields if values.get(name) is not None}
                proofs.append({"remote_id": int(values["id"]), "digest": reconciliation_digest(image, fields),
                               "identity": identity, "identity_proven": bool(identity_fields) and len(identity) == len(identity_fields)})
            conn.commit()
            return {"read_only": True, "state": "checked", "table": table, "branch_id": branch_id,
                    "device_id": device["device_id"], "fields": fields, "missing_columns": missing,
                    "rows": proofs, "complete": complete,
                    "next_id": int(rows[-1][0]) if rows and not complete else 0}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Content reconciliation unavailable") from None

    @app.post("/sync/receipts/check")
    def check_invoice_receipts(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Read-only recovery proof for invoices previously accepted by this tenant."""
        try:
            branch_id = _positive_int(body.get("branch_id"), "branch")
            requested = body.get("offline_uuids")
            if not isinstance(requested, list) or len(requested) > 500 or any(
                    not isinstance(value, str) or not 16 <= len(value) <= 80 for value in requested):
                raise SyncPayloadError("Invalid receipt identities")
            if len(set(requested)) != len(requested):
                raise SyncPayloadError("Duplicate receipt identity")
        except (SyncPayloadError, TypeError):
            raise HTTPException(400, "Invalid receipt check") from None
        if branch_id != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        valid = {}
        missing = []
        for value in requested:
            try:
                valid[value] = str(uuid.UUID(value))
            except (ValueError, TypeError, AttributeError):
                missing.append(value)
        tenant = tenant_id()
        original_by_uuid = {normalized: original for original, normalized in valid.items()}
        ensure_schema(conn)
        try:
            require_branch(conn, branch_id)
            receipts = {}
            if valid:
                cursor = conn.execute("""SELECT r.offline_uuid,r.remote_invoice_id,r.invoice_number,r.total_amount
                    FROM sherif_sync_invoice_receipts r JOIN invoices i
                      ON i.id=r.remote_invoice_id AND i.branch_id=r.branch_id
                     AND i.offline_uuid=r.offline_uuid
                    WHERE r.tenant_id=%s AND r.branch_id=%s AND r.offline_uuid=ANY(%s::uuid[])
                      AND i.invoice_number=COALESCE(r.invoice_number,'')
                      AND abs(i.total_amount::numeric-r.total_amount)<=0.001
                    ORDER BY r.offline_uuid""", (tenant, branch_id, list(valid.values())))
                for identity, remote_id, number, total in cursor.fetchall():
                    receipts[original_by_uuid[str(identity)]] = {"confirmed": True, "remote_invoice_id": int(remote_id),
                                                                 "invoice_number": number or "", "total_amount": total}
            resolved = set(receipts)
            missing.extend(original for original, normalized in valid.items() if normalized not in resolved)
            conn.commit()
            return {"branch_id": branch_id, "receipts": receipts, "missing": missing, "read_only": True}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Invoice receipt check unavailable") from None

    @app.get("/device-history/cancellations")
    def device_history_cancellations(request: Request, after: int = 0,
                                     actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Deliver only reversal invoices for the authenticated source device."""
        branch_id = actor["branch_id"]
        from sherif_device_auth import authenticate_device
        try:
            device = authenticate_device(conn, request.headers, branch_id)
        except ValueError:
            raise HTTPException(403, "Enrolled device credential required") from None
        ensure_schema(conn)
        ensure_history_schema(conn)
        ensure_correction_schema(conn)
        try:
            if type(after) is not int or after < 0:
                raise HTTPException(400, "Invalid cancellation cursor")
            require_branch(conn, branch_id)
            state = conn.execute("SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s",
                                 (tenant_id(), branch_id)).fetchone()
            if not state:
                raise HTTPException(409, "Branch snapshot required")
            from sherif_device_history import page_cancellations
            result = page_cancellations(conn, tenant_id=tenant_id(), branch_id=branch_id,
                device_id=device["device_id"], generation=str(state[0]), after=after)
            return result
        except HTTPException:
            conn.rollback()
            raise
        except ValueError:
            conn.rollback()
            raise HTTPException(409, "Cancellation history could not be verified") from None
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Cancellation history unavailable") from None

    @app.post("/device-history/received")
    def acknowledge_device_history(body: dict, request: Request,
                                   actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Idempotently confirm local receipt of a delivered reversal page."""
        branch_id = actor["branch_id"]
        from sherif_device_auth import authenticate_device
        try:
            device = authenticate_device(conn, request.headers, branch_id)
        except ValueError:
            raise HTTPException(403, "Enrolled device credential required") from None
        ensure_schema(conn)
        ensure_history_schema(conn)
        try:
            state = conn.execute("SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s",
                                 (tenant_id(), branch_id)).fetchone()
            if not state:
                raise HTTPException(409, "Branch snapshot required")
            from sherif_device_history import acknowledge_cancellations
            return acknowledge_cancellations(conn, tenant_id=tenant_id(), branch_id=branch_id,
                device_id=device["device_id"], generation=str(state[0]), body=body)
        except HTTPException:
            conn.rollback()
            raise
        except ValueError:
            conn.rollback()
            raise HTTPException(409, "Cancellation receipt conflicts with current device history") from None
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Cancellation receipt unavailable") from None

    @app.get("/documents/corrections/preview")
    def document_correction_preview(request: Request, kind: str, branch_id: int, number: str,
                                    actor=Depends(actor_dep), conn=Depends(db_dep)):
        if actor.get('role') not in {'Super_Admin','Admin','Manager'}:
            raise HTTPException(403,'Manager approval required')
        if branch_id!=actor['branch_id']:
            raise HTTPException(403,'Branch access denied')
        from sherif_device_auth import authenticate_device
        try: authenticate_device(conn,request.headers,branch_id)
        except ValueError: raise HTTPException(403,'Enrolled device credential required') from None
        ensure_correction_schema(conn)
        try:
            from sherif_document_corrections import preview
            result=preview(conn,tenant_id(),actor['id'],kind,branch_id,number)
            conn.commit()
            return result
        except PermissionError:
            conn.rollback();raise HTTPException(403,'Correction access denied') from None
        except ValueError:
            conn.rollback();raise HTTPException(409,'Source document cannot be safely corrected') from None
        except Exception:
            conn.rollback();raise HTTPException(503,'Document correction preview unavailable') from None

    @app.post("/documents/corrections/apply")
    def apply_document_correction(body: dict, request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        if actor.get('role') not in {'Super_Admin','Admin','Manager'}:
            raise HTTPException(403,'Manager approval required')
        try:
            branch=_positive_int(body.get('branch_id'),'branch')
            generation=str(uuid.UUID(str(body.get('sync_generation'))))
            payload_device=str(uuid.UUID(str(body.get('device_id'))))
        except (SyncPayloadError,ValueError,TypeError,AttributeError):
            raise HTTPException(400,'Invalid document correction') from None
        if branch!=actor['branch_id']:raise HTTPException(403,'Branch access denied')
        from sherif_device_auth import authenticate_device
        try:device=authenticate_device(conn,request.headers,branch)
        except ValueError:raise HTTPException(403,'Enrolled device credential required') from None
        if device['device_id']!=payload_device:raise HTTPException(403,'Correction device identity mismatch')
        ensure_schema(conn);ensure_reset_schema(conn);ensure_correction_schema(conn)
        try:
            conn.execute('BEGIN')
            from views.branch_reset_service import check_upload_generation
            check_upload_generation(conn,branch,generation)
            state=conn.execute('SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s FOR SHARE',(tenant_id(),branch)).fetchone()
            if not state or str(state[0])!=generation:raise HTTPException(409,'Branch generation mismatch')
            from sherif_document_corrections import apply
            result=apply(conn,tenant_id(),actor,body)
            conn.commit()
            return result
        except HTTPException:
            conn.rollback();raise
        except PermissionError:
            conn.rollback();raise HTTPException(403,'Correction approval or scope is invalid') from None
        except ValueError:
            conn.rollback();raise HTTPException(409,'Correction conflicts with current stock or source document') from None
        except Exception:
            conn.rollback();raise HTTPException(503,'Correction was not committed; retry with the same identity') from None

    @app.post("/documents/corrections/cancel-pending")
    def cancel_pending_document_correction(body: dict, request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        if actor.get('role') not in {'Super_Admin','Admin','Manager'}:
            raise HTTPException(403,'Manager approval required')
        try:
            branch=_positive_int(body.get('branch_id'),'branch')
            generation=str(uuid.UUID(str(body.get('sync_generation'))))
            payload_device=str(uuid.UUID(str(body.get('device_id'))))
        except (SyncPayloadError,ValueError,TypeError,AttributeError):
            raise HTTPException(400,'Invalid correction cancellation') from None
        if branch!=actor['branch_id']:raise HTTPException(403,'Branch access denied')
        from sherif_device_auth import authenticate_device
        try:device=authenticate_device(conn,request.headers,branch)
        except ValueError:raise HTTPException(403,'Enrolled device credential required') from None
        if device['device_id']!=payload_device:raise HTTPException(403,'Correction device identity mismatch')
        ensure_schema(conn);ensure_reset_schema(conn);ensure_correction_schema(conn)
        try:
            conn.execute('BEGIN')
            from views.branch_reset_service import check_upload_generation
            check_upload_generation(conn,branch,generation)
            state=conn.execute('SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s FOR SHARE',(tenant_id(),branch)).fetchone()
            if not state or str(state[0])!=generation:raise HTTPException(409,'Branch generation mismatch')
            from sherif_document_corrections import cancel_pending
            result=cancel_pending(conn,tenant_id(),actor,body)
            conn.commit()
            return result
        except HTTPException:
            conn.rollback();raise
        except PermissionError:
            conn.rollback();raise HTTPException(403,'Correction cancellation scope is invalid') from None
        except ValueError:
            conn.rollback();raise HTTPException(409,'Correction cannot be cancelled or request conflicts') from None
        except Exception:
            conn.rollback();raise HTTPException(503,'Correction cancellation unavailable') from None

    @app.post("/sync/device-heartbeat")
    def device_heartbeat(body: dict, request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Accept bounded queue telemetry only from the enrolled device credential."""
        try:
            branch_id = _positive_int(body.get("branch_id"), "branch")
            pending_invoices = body.get("pending_invoices")
            pending_operations = body.get("pending_operations")
            if any(type(value) is not int or value < 0 or value > 10_000_000
                   for value in (pending_invoices, pending_operations)):
                raise SyncPayloadError("Invalid pending counts")
            body_device_id = str(uuid.UUID(str(body.get("device_id"))))
        except (SyncPayloadError, ValueError, TypeError, AttributeError):
            raise HTTPException(400, "Invalid device heartbeat") from None
        if branch_id != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        from sherif_device_auth import authenticate_device
        try:
            try:
                device = authenticate_device(conn, request.headers, branch_id)
            except ValueError:
                raise HTTPException(403, "Enrolled device credential required") from None
            if body_device_id != device["device_id"]:
                raise HTTPException(403, "Device identity mismatch")
            ensure_schema(conn)
            require_branch(conn, branch_id)
            conn.execute("""INSERT INTO branch_device_heartbeats
                (device_id,branch_id,pending_invoices,pending_operations,last_seen_at)
                VALUES(%s,%s,%s,%s,now()) ON CONFLICT(device_id,branch_id) DO UPDATE SET
                pending_invoices=EXCLUDED.pending_invoices,
                pending_operations=EXCLUDED.pending_operations,last_seen_at=now()""",
                (device["device_id"], branch_id, pending_invoices, pending_operations))
            conn.commit()
            return {"accepted": True, "device_id": device["device_id"], "branch_id": branch_id}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Device heartbeat unavailable") from None

    @app.get("/sync/settlement-authority")
    def settlement_authority(request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Return only the settlement authority bound to this authenticated device."""
        branch_id = actor["branch_id"]
        from sherif_device_auth import authenticate_device
        try:
            device = authenticate_device(conn, request.headers, branch_id)
        except ValueError:
            raise HTTPException(403, "Enrolled device credential required") from None
        ensure_settlement_schema(conn)
        try:
            require_branch(conn, branch_id)
            row = conn.execute("""SELECT branch_id,device_id,authority_uuid,approved_by,approved_at,is_released
                FROM branch_settlement_authorities WHERE branch_id=%s""", (branch_id,)).fetchone()
            authority = None
            if row and str(row[1]) == device["device_id"] and not bool(row[5]):
                authority = {"branch_id": int(row[0]), "device_id": str(row[1]),
                             "authority_uuid": str(row[2]), "approved_by": int(row[3]),
                             "approved_at": str(row[4]), "is_released": 0}
            conn.commit()
            return {"branch_id": branch_id, "device_id": device["device_id"], "authority": authority}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Settlement authority unavailable") from None

    @app.post("/sync/exception-settlement")
    def receive_exception_settlement(body: dict, request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Apply one authorized exception settlement and its receipt atomically."""
        try:
            settlement_id = str(uuid.UUID(str(body.get("settlement_uuid"))))
            invoice_id = str(uuid.UUID(str(body.get("invoice_uuid"))))
            authority_id = str(uuid.UUID(str(body.get("authority_uuid"))))
            generation = str(uuid.UUID(str(body.get("sync_generation"))))
            branch_id = _positive_int(body.get("branch_id"), "branch")
            actor_id = _positive_int(body.get("actor_id"), "actor")
            device_id = str(uuid.UUID(str(body.get("device_id"))))
            reference = body.get("item_reference")
            if (not isinstance(reference, dict) or reference.get("table") != "items"
                    or type(reference.get("remote_id")) is not int or reference["remote_id"] <= 0
                    or type(reference.get("local_id")) is not int or reference["local_id"] <= 0):
                raise ValueError
            quantity = body.get("quantity")
            amount = Decimal(str(quantity))
            if not isinstance(quantity, str) or not amount.is_finite() or amount <= 0 or amount > Decimal("1000000000"):
                raise ValueError
        except (ValueError, TypeError, InvalidOperation, AttributeError):
            raise HTTPException(400, "Invalid exception settlement") from None
        if branch_id != actor["branch_id"] or actor_id != actor["id"]:
            raise HTTPException(403, "Settlement identity scope mismatch")
        from sherif_device_auth import authenticate_device
        try:
            device = authenticate_device(conn, request.headers, branch_id)
        except ValueError:
            raise HTTPException(403, "Enrolled device credential required") from None
        if device["device_id"] != device_id:
            raise HTTPException(403, "Settlement device identity mismatch")
        ensure_schema(conn)
        ensure_settlement_schema(conn)
        try:
            generation_row = conn.execute("SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s FOR SHARE",
                                          (tenant_id(), branch_id)).fetchone()
            if not generation_row or str(generation_row[0]) != generation:
                raise HTTPException(409, "Branch generation mismatch")
            require_branch(conn, branch_id)
            invoice = conn.execute("SELECT id,branch_id FROM invoices WHERE offline_uuid=%s", (invoice_id,)).fetchone()
            if not invoice or int(invoice[1]) != branch_id:
                raise HTTPException(409, "Settlement invoice is not present in the branch")
            # Hash exactly the stable client payload; sync_generation is transport scope, not receipt content.
            payload = {key: body[key] for key in ("settlement_uuid", "branch_id", "invoice_uuid", "item_reference",
                       "quantity", "device_id", "authority_uuid", "actor_id")}
            canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            from control_services import apply_exception_settlement
            result = apply_exception_settlement(conn, settlement_uuid=settlement_id, branch_id=branch_id,
                item_id=reference["remote_id"], invoice_id=int(invoice[0]), invoice_identity=invoice_id,
                device_id=device_id, authority_uuid=authority_id, quantity=str(amount), actor_id=actor_id,
                payload_json=canonical, sync_status="confirmed", invoice_table="invoices")
            conn.commit()
            return result
        except HTTPException:
            conn.rollback()
            raise
        except PermissionError:
            conn.rollback()
            raise HTTPException(403, "Settlement authority or user permission is invalid") from None
        except ValueError:
            conn.rollback()
            raise HTTPException(409, "Settlement conflicts with current invoice or stock evidence") from None
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Exception settlement unavailable; retry with the same identity") from None

    @app.get("/sync/exception-targets")
    def exception_targets(request: Request, after_id: int = 0, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Return bounded branch exception evidence and authoritative settled totals."""
        if type(after_id) is not int or after_id < 0:
            raise HTTPException(400, "Invalid exception cursor")
        branch_id = actor["branch_id"]
        from sherif_device_auth import authenticate_device
        try:
            device = authenticate_device(conn, request.headers, branch_id)
        except (ValueError, AttributeError):
            raise HTTPException(403, "Enrolled device credential required") from None
        ensure_settlement_schema(conn)
        try:
            require_branch(conn, branch_id)
            authority = conn.execute("SELECT authority_uuid,is_released FROM branch_settlement_authorities WHERE branch_id=%s AND device_id=%s",
                                     (branch_id, device["device_id"])).fetchone()
            if not authority or bool(authority[1]):
                raise HTTPException(403, "Device has no active settlement authority")
            rows = conn.execute("""SELECT i.id,i.offline_uuid,i.invoice_number,i.notes,i.user_id,b.branch_name,u.username
                FROM invoices i JOIN branches b ON b.id=i.branch_id LEFT JOIN users u ON u.id=i.user_id
                WHERE i.branch_id=%s AND i.id>%s ORDER BY i.id LIMIT 101""", (branch_id, after_id)).fetchall()
            complete = len(rows) <= 100
            page = rows[:100]
            targets, unresolved = [], []
            for row in page:
                try:
                    notes = row[3] if isinstance(row[3], dict) else json.loads(row[3] or "{}")
                except (ValueError, TypeError):
                    unresolved.append({"id": int(row[0]), "reason": "invalid_invoice_notes"})
                    continue
                exceptions = notes.get("stock_exceptions", []) if isinstance(notes, dict) else []
                if not exceptions:
                    continue
                normalized = []
                for exception in exceptions:
                    try:
                        item_id = _positive_int(exception.get("item_id"), "item")
                        shortfall = Decimal(str(exception.get("shortfall_qty")))
                        if not shortfall.is_finite() or shortfall <= 0:
                            raise ValueError
                        settled_row = conn.execute("""SELECT COALESCE(SUM(quantity::numeric),0)
                            FROM exception_settlements WHERE branch_id=%s AND item_id=%s AND invoice_identity=%s""",
                            (branch_id, item_id, str(row[1]))).fetchone()
                        settled = Decimal(str(settled_row[0] or 0))
                        normalized.append({**exception, "item_id": item_id,
                                           "shortfall_qty": str(shortfall), "central_settled_qty": str(settled)})
                    except (AttributeError, TypeError, ValueError, InvalidOperation):
                        unresolved.append({"id": int(row[0]), "reason": "invalid_exception_reference"})
                if normalized:
                    targets.append({"id": int(row[0]), "branch_id": branch_id,
                        "user_id": int(row[4]) if row[4] is not None else 0,
                        "offline_uuid": str(row[1]), "invoice_number": row[2] or "",
                        "branch_name": row[5] or "", "username": row[6] or "", "exceptions": normalized})
            conn.commit()
            return {"branch_id": branch_id, "device_id": device["device_id"],
                    "authority_uuid": str(authority[0]), "targets": targets, "unresolved": unresolved,
                    "complete": complete, "next_id": int(page[-1][0]) if page and not complete else 0}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Exception targets unavailable") from None

    @app.get("/sync/branch-resets")
    def branch_reset_commands(request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Return only reset commands addressed to this authenticated device."""
        from sherif_device_auth import authenticate_device
        try:
            device = authenticate_device(conn, request.headers, actor["branch_id"])
        except ValueError:
            raise HTTPException(403, "Enrolled device credential required") from None
        try:
            ensure_reset_schema(conn)
            from views.branch_reset_service import commands_for_device
            result = commands_for_device(conn, device)
            conn.commit()
            return result
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Branch reset commands unavailable") from None

    @app.post("/sync/branch-reset-ack")
    def acknowledge_branch_reset(body: dict, request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        try:
            reset_id = str(uuid.UUID(str(body.get("reset_id"))))
            generation = str(uuid.UUID(str(body.get("generation"))))
            status = body.get("status")
            error = body.get("error")
            if status not in ("applied", "failed") or (error is not None and not isinstance(error, str)):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise HTTPException(400, "Invalid branch reset acknowledgement") from None
        from sherif_device_auth import authenticate_device
        try:
            device = authenticate_device(conn, request.headers, actor["branch_id"])
        except ValueError:
            raise HTTPException(403, "Enrolled device credential required") from None
        try:
            ensure_reset_schema(conn)
            from views.branch_reset_service import acknowledge
            result = acknowledge(conn, device, reset_id, generation, status, error)
            conn.commit()
            return result
        except HTTPException:
            conn.rollback()
            raise
        except ValueError:
            conn.rollback()
            raise HTTPException(409, "Reset acknowledgement does not match an assigned command") from None
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Branch reset acknowledgement unavailable") from None

    @app.post("/sync/erp-receipts/check")
    def check_erp_receipts(body: dict, request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        try:
            branch_id=_positive_int(body.get('branch_id'),'branch');probes=body.get('probes')
            if (not isinstance(probes,list) or len(probes)>100 or any(not isinstance(p,dict) for p in probes)):
                raise ValueError
            normalized=[]
            for probe in probes:
                identity=str(uuid.UUID(str(probe.get('transaction_uuid'))));digest=probe.get('payload_hash')
                if not isinstance(digest,str) or len(digest)!=64 or any(ch not in '0123456789abcdef' for ch in digest):raise ValueError
                normalized.append((identity,digest))
            if len({identity for identity,_ in normalized})!=len(normalized):raise ValueError
        except (ValueError,TypeError,AttributeError):raise HTTPException(400,'Invalid ERP receipt probe') from None
        if branch_id!=actor['branch_id']:raise HTTPException(403,'Branch access denied')
        from sherif_device_auth import authenticate_device
        try:device=authenticate_device(conn,request.headers,branch_id)
        except ValueError:raise HTTPException(403,'Enrolled device credential required') from None
        try:
            ensure_erp_schema(conn);tenant=tenant_id();receipts={}
            for identity,digest in normalized:
                row=conn.execute('''SELECT payload_hash,branch_id,device_id FROM sherif_sync_erp_receipts
                    WHERE tenant_id=%s AND transaction_uuid=%s''',(tenant,identity)).fetchone()
                if not row:receipts[identity]='receipt_missing'
                elif int(row[1])==branch_id and str(row[2])==device['device_id'] and row[0].strip()==digest:
                    receipts[identity]='receipt_hash_match'
                else:receipts[identity]='receipt_hash_conflict'
            conn.commit()
            return {'branch_id':branch_id,'device_id':device['device_id'],'receipts':receipts,
                    'read_only':True,'assurance':'receipt_hash_only'}
        except HTTPException:conn.rollback();raise
        except Exception:conn.rollback();raise HTTPException(503,'ERP receipt check unavailable') from None

    @app.post('/sync/erp')
    def receive_erp_transaction(body: dict, request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        from sherif_device_auth import authenticate_device
        try:device=authenticate_device(conn,request.headers,actor['branch_id'])
        except ValueError:raise HTTPException(403,'Enrolled device credential required') from None
        try:
            ensure_schema(conn);ensure_erp_schema(conn)
            from sherif_erp_sync import apply_transaction,ERPConflict
            tenant=tenant_id()
            ensure_reset_schema(conn)
            conn.execute('BEGIN')
            from views.branch_reset_service import check_upload_generation
            check_upload_generation(conn,actor['branch_id'],body.get('sync_generation'))
            result=apply_transaction(conn,tenant_id=tenant,branch_id=actor['branch_id'],
                device_id=device['device_id'],actor_id=actor['id'],role=actor['role'],body=body)
            conn.commit()
            return result
        except HTTPException:conn.rollback();raise
        except PermissionError:conn.rollback();raise HTTPException(403,'ERP operation is not authorized for this user') from None
        except ValueError:conn.rollback();raise HTTPException(409,'ERP transaction conflicts with current server data or identity mappings') from None
        except Exception:conn.rollback();raise HTTPException(503,'ERP transaction unavailable; local operation remains queued') from None

    @app.post("/sync/invoice-number-range")
    def reserve_invoice_number_range(body: dict, request: Request, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Reserve one branch-wide block, idempotently scoped to the enrolled device request."""
        try:
            branch_id = _positive_int(body.get("branch_id"), "branch")
            request_uuid = str(uuid.UUID(str(body.get("request_uuid"))))
            generation = str(uuid.UUID(str(body.get("sync_generation"))))
            if body.get("number_format") != "fixed_v1":
                raise SyncPayloadError("Unsupported invoice number format")
        except (SyncPayloadError, ValueError, TypeError, AttributeError):
            raise HTTPException(400, "Invalid invoice number reservation") from None
        if branch_id != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        from sherif_device_auth import authenticate_device
        try:
            device = authenticate_device(conn, request.headers, branch_id)
        except ValueError:
            raise HTTPException(403, "Enrolled device credential required") from None
        tenant = tenant_id()
        ensure_schema(conn)
        prefix = ""
        try:
            require_branch(conn, branch_id)
            state = conn.execute("""SELECT generation FROM sherif_sync_branch_state
                WHERE tenant_id=%s AND branch_id=%s FOR SHARE""", (tenant, branch_id)).fetchone()
            if not state or str(state[0]) != generation:
                raise HTTPException(409, "Branch generation mismatch")
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                         (tenant + ":invoice-numbers:" + str(branch_id) + ":" + prefix,))
            prior = conn.execute("""SELECT branch_id,sync_generation,number_format,prefix,range_start,range_end
                FROM sherif_sync_invoice_number_ranges WHERE tenant_id=%s AND device_id=%s
                AND request_uuid=%s FOR UPDATE""", (tenant, device["device_id"], request_uuid)).fetchone()
            if prior:
                if (int(prior[0]) != branch_id or str(prior[1]) != generation
                        or prior[2] != "fixed_v1" or prior[3] != prefix):
                    raise HTTPException(409, "Invoice range request identity conflict")
                conn.commit()
                return {"branch_id": branch_id, "device_id": device["device_id"],
                        "request_uuid": request_uuid, "sync_generation": generation,
                        "number_format": "fixed_v1", "prefix": prefix,
                        "start": int(prior[4]), "end": int(prior[5]), "duplicate": True}
            branch_prefix = str(branch_id).zfill(2)
            max_row = conn.execute("""SELECT COALESCE(MAX(CASE
                    WHEN split_part(invoice_number,'-',1)=%s
                     AND split_part(invoice_number,'-',2) ~ '^[0-9]{6,}$'
                    THEN split_part(invoice_number,'-',2)::BIGINT ELSE 0 END),0)
                FROM invoices WHERE branch_id=%s""", (branch_prefix, branch_id)).fetchone()
            minimum_next = int(max_row[0] or 0) + 1
            conn.execute("""INSERT INTO sherif_sync_invoice_number_counters
                (tenant_id,branch_id,number_format,prefix,next_value) VALUES(%s,%s,'fixed_v1',%s,1)
                ON CONFLICT(tenant_id,branch_id,number_format,prefix) DO NOTHING""",
                (tenant, branch_id, prefix))
            counter = conn.execute("""SELECT next_value FROM sherif_sync_invoice_number_counters
                WHERE tenant_id=%s AND branch_id=%s AND number_format='fixed_v1' AND prefix=%s FOR UPDATE""",
                (tenant, branch_id, prefix)).fetchone()
            start = max(int(counter[0]), minimum_next)
            end = start + 999
            if end > 999_999_999_999:
                raise HTTPException(409, "Invoice number range exhausted")
            conn.execute("""UPDATE sherif_sync_invoice_number_counters SET next_value=%s
                WHERE tenant_id=%s AND branch_id=%s AND number_format='fixed_v1' AND prefix=%s""",
                (end + 1, tenant, branch_id, prefix))
            conn.execute("""INSERT INTO sherif_sync_invoice_number_ranges
                (tenant_id,branch_id,device_id,request_uuid,sync_generation,number_format,prefix,range_start,range_end)
                VALUES(%s,%s,%s,%s,%s,'fixed_v1',%s,%s,%s)""",
                (tenant, branch_id, device["device_id"], request_uuid, generation, prefix, start, end))
            conn.commit()
            return {"branch_id": branch_id, "device_id": device["device_id"],
                    "request_uuid": request_uuid, "sync_generation": generation,
                    "number_format": "fixed_v1", "prefix": prefix,
                    "start": start, "end": end, "duplicate": False}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Invoice number reservation unavailable") from None

    @app.post("/sync/transfer-receipt")
    def receive_transfer_receipt(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Acknowledge one transfer receipt once, for the authenticated destination branch."""
        try:
            transfer_id = _positive_int(body.get("transfer_id"), "transfer")
            branch_id = _positive_int(body.get("branch_id"), "branch")
            generation = str(uuid.UUID(str(body.get("sync_generation"))))
        except (SyncPayloadError, ValueError, TypeError, AttributeError):
            raise HTTPException(400, "Invalid transfer receipt") from None
        if branch_id != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        tenant = tenant_id()
        ensure_schema(conn)
        try:
            require_branch(conn, branch_id)
            state = conn.execute("""SELECT generation FROM sherif_sync_branch_state
                WHERE tenant_id=%s AND branch_id=%s FOR SHARE""", (tenant, branch_id)).fetchone()
            if not state or str(state[0]) != generation:
                raise HTTPException(409, "Branch generation mismatch")
            transfer = conn.execute("""SELECT id,to_branch_id,status,received_by
                FROM transfer_logs WHERE id=%s FOR UPDATE""", (transfer_id,)).fetchone()
            if not transfer:
                raise HTTPException(404, "Transfer not found")
            if int(transfer[1]) != branch_id:
                raise HTTPException(403, "Transfer belongs to another branch")
            current_status = str(transfer[2] or "")
            if current_status.startswith("مكتملة ومستلمة بواسطة الكاشير:"):
                conn.commit()
                return {"transfer_id": transfer_id, "branch_id": branch_id,
                        "status": current_status, "duplicate": True}
            if current_status != "بانتظار تأكيد الكاشير":
                raise HTTPException(409, "Transfer is not awaiting receipt")
            receiver = str(actor.get("username") or actor["id"])[:120]
            receipt_status = "مكتملة ومستلمة بواسطة الكاشير: " + receiver
            updated = conn.execute("""UPDATE transfer_logs SET status=%s,received_by=%s
                WHERE id=%s AND to_branch_id=%s AND status=%s
                RETURNING id,to_branch_id,status""",
                (receipt_status, receiver, transfer_id, branch_id, "بانتظار تأكيد الكاشير")).fetchone()
            if not updated:
                raise HTTPException(409, "Transfer state changed")
            conn.commit()
            return {"transfer_id": int(updated[0]), "branch_id": int(updated[1]),
                    "status": str(updated[2]), "duplicate": False}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Transfer receipt unavailable") from None

    @app.post("/sync/shift-close")
    def receive_shift_close(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Record closure evidence for already-synced invoices; never replays sales or stock."""
        try:
            branch_id = _positive_int(body.get("branch_id"), "branch")
            shift_number = _positive_int(body.get("shift_number"), "shift number")
            shift_date = __import__("datetime").date.fromisoformat(str(body.get("shift_date")))
            generation = str(uuid.UUID(str(body.get("sync_generation"))))
            raw_ids = body.get("invoice_uuids")
            if not isinstance(raw_ids, list) or not raw_ids or len(raw_ids) > 5000:
                raise SyncPayloadError("Invalid shift invoices")
            invoice_ids = [str(uuid.UUID(str(value))) for value in raw_ids]
            if len(set(invoice_ids)) != len(invoice_ids):
                raise SyncPayloadError("Duplicate shift invoice identity")
            shift_uuid = str(uuid.UUID(str(body.get("shift_uuid")))) if body.get("shift_uuid") else None
            device_id = str(body.get("device_id") or "").strip()
            if len(device_id) > 120:
                raise SyncPayloadError("Invalid device identity")
        except (SyncPayloadError, ValueError, TypeError, AttributeError):
            raise HTTPException(400, "Invalid shift close") from None
        if branch_id != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        tenant = tenant_id()
        ensure_schema(conn)
        try:
            require_branch(conn, branch_id)
            state = conn.execute("""SELECT generation FROM sherif_sync_branch_state
                WHERE tenant_id=%s AND branch_id=%s FOR SHARE""", (tenant, branch_id)).fetchone()
            if not state or str(state[0]) != generation:
                raise HTTPException(409, "Branch generation mismatch")
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                         (tenant + ":shift:" + str(branch_id) + ":" + shift_date.isoformat() + ":" + str(shift_number),))
            cursor = conn.execute("""SELECT offline_uuid,sync_generation,shift_uuid,source_device_id,total_amount
                FROM invoices WHERE branch_id=%s AND offline_uuid=ANY(%s::uuid[])""",
                (branch_id, invoice_ids))
            rows = cursor.fetchall()
            found = {str(row[0]): row for row in rows}
            if set(found) != set(invoice_ids):
                raise HTTPException(409, "Some shift invoices are not synced to this branch")
            for row in rows:
                if str(row[1]) != generation:
                    raise HTTPException(409, "Shift invoice generation mismatch")
                if shift_uuid and str(row[2] or "") != shift_uuid:
                    raise HTTPException(409, "Shift invoice identity mismatch")
                if device_id and row[3] and str(row[3]) != device_id:
                    raise HTTPException(409, "Shift invoice device mismatch")
            invoice_total = sum((Decimal(str(row[4] or 0)) for row in rows), Decimal(0))
            invoice_ids_hash = hashlib.sha256("\n".join(sorted(invoice_ids)).encode("ascii")).hexdigest()
            key = (tenant, branch_id, shift_date.isoformat(), shift_number)
            prior = conn.execute("""SELECT invoice_ids_hash,sync_generation,invoice_count,invoice_total,shift_uuid
                FROM sherif_sync_shift_receipts WHERE tenant_id=%s AND branch_id=%s
                AND shift_date=%s AND shift_number=%s FOR UPDATE""", key).fetchone()
            if prior:
                same_uuid = (str(prior[4] or "") == str(shift_uuid or ""))
                if (prior[0].strip() != invoice_ids_hash or str(prior[1]) != generation
                        or int(prior[2]) != len(invoice_ids) or Decimal(str(prior[3])) != invoice_total or not same_uuid):
                    raise HTTPException(409, "Shift close identity payload conflict")
                conn.commit()
                return {"branch_id": branch_id, "shift_date": shift_date.isoformat(),
                        "shift_number": shift_number, "shift_uuid": shift_uuid,
                        "invoice_count": len(invoice_ids), "invoice_total": str(invoice_total),
                        "duplicate": True}
            conn.execute("""INSERT INTO sherif_sync_shift_receipts
                (tenant_id,branch_id,shift_date,shift_number,shift_uuid,device_id,sync_generation,
                 invoice_count,invoice_total,invoice_ids_hash)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                (tenant, branch_id, shift_date.isoformat(), shift_number, shift_uuid, device_id,
                 generation, len(invoice_ids), invoice_total, invoice_ids_hash))
            conn.commit()
            return {"branch_id": branch_id, "shift_date": shift_date.isoformat(),
                    "shift_number": shift_number, "shift_uuid": shift_uuid,
                    "invoice_count": len(invoice_ids), "invoice_total": str(invoice_total),
                    "duplicate": False}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Shift close unavailable") from None

    @app.get("/sync/shift-summary")
    def read_shift_summary(branch_id: int, shift_date: str, actor=Depends(actor_dep), conn=Depends(db_dep)):
        """Read totals only from confirmed shift receipts; never infer unclosed sales."""
        try:
            branch_id = _positive_int(branch_id, "branch")
            from datetime import date
            selected_date = date.fromisoformat(str(shift_date))
        except (SyncPayloadError, ValueError, TypeError):
            raise HTTPException(400, "Invalid shift summary request") from None
        if branch_id != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        tenant = tenant_id()
        ensure_schema(conn)
        try:
            require_branch(conn, branch_id)
            row = conn.execute("""SELECT COUNT(*),COALESCE(SUM(invoice_count),0),
                    COALESCE(SUM(invoice_total),0)
                FROM sherif_sync_shift_receipts WHERE tenant_id=%s AND branch_id=%s AND shift_date=%s""",
                (tenant, branch_id, selected_date.isoformat())).fetchone()
            shift_count, invoice_count, total = int(row[0]), int(row[1]), Decimal(str(row[2] or 0))
            conn.commit()
            return {"branch_id": branch_id, "shift_date": selected_date.isoformat(),
                    "shift_count": shift_count, "invoice_count": invoice_count,
                    "net_sales": str(total), "invoices_total": str(total),
                    "confirmed_only": True}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Central shift summary unavailable") from None

    @app.post("/sync/invoice-reconcile")
    def reconcile(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        ensure_schema(conn)
        try:
            branch = _positive_int(body.get("branch_id"), "branch")
            rows = body.get("invoices")
            if not isinstance(rows, list) or len(rows) > 500:
                raise SyncPayloadError("Invalid reconciliation batch")
            identities = [str(uuid.UUID(str(row.get("offline_uuid")))) for row in rows if isinstance(row, dict)]
            if len(identities) != len(rows):
                raise SyncPayloadError("Invalid invoice identity")
        except (SyncPayloadError, ValueError, TypeError):
            raise HTTPException(400, "Invalid reconciliation request") from None
        if branch != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        tenant = tenant_id()
        generation_row = conn.execute("SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s", (tenant, branch)).fetchone()
        if not generation_row:
            raise HTTPException(409, "Branch snapshot required")
        found = []
        for identity in identities:
            row = conn.execute("""SELECT i.id,i.offline_uuid,i.invoice_number,i.total_amount
                FROM invoices i JOIN sherif_sync_invoice_receipts r ON r.remote_invoice_id=i.id
                WHERE r.tenant_id=%s AND r.offline_uuid=%s AND i.branch_id=%s""", (tenant, identity, branch)).fetchone()
            if row:
                found.append({"state": "found", "match_source": "offline_uuid", "offline_uuid": str(row[1]),
                              "remote_invoice_id": int(row[0]), "invoice_number": row[2] or "",
                              "total_amount": row[3]})
            else:
                found.append({"state": "missing", "offline_uuid": identity})
        conn.commit()
        return {"branch_id": branch, "invoices": found}

    @app.post("/sync/invoice")
    def receive_invoice(body: dict, actor=Depends(actor_dep), conn=Depends(db_dep)):
        try:
            invoice = parse_invoice_payload(body)
        except SyncPayloadError as exc:
            raise HTTPException(400, str(exc)) from None
        if invoice["branch_id"] != actor["branch_id"]:
            raise HTTPException(403, "Branch access denied")
        tenant = tenant_id()
        ensure_schema(conn)
        ensure_reset_schema(conn)
        try:
            conn.execute("BEGIN")
            from views.branch_reset_service import check_upload_generation
            check_upload_generation(conn,invoice["branch_id"],invoice["sync_generation"])
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (tenant + ":" + invoice["offline_uuid"],))
            state = conn.execute("SELECT generation FROM sherif_sync_branch_state WHERE tenant_id=%s AND branch_id=%s FOR SHARE", (tenant, invoice["branch_id"])).fetchone()
            if not state or str(state[0]) != invoice["sync_generation"]:
                conn.rollback()
                raise HTTPException(409, "Branch generation mismatch")
            prior = conn.execute("SELECT payload_hash,remote_invoice_id,invoice_number,total_amount,branch_id,sync_generation FROM sherif_sync_invoice_receipts WHERE tenant_id=%s AND offline_uuid=%s", (tenant, invoice["offline_uuid"])).fetchone()
            if prior:
                if (prior[0].strip() != invoice["payload_hash"] or int(prior[4]) != invoice["branch_id"]
                        or str(prior[5]) != invoice["sync_generation"]):
                    conn.rollback()
                    raise HTTPException(409, "Invoice identity payload conflict")
                conn.commit()
                return {"remote_invoice_id": int(prior[1]), "invoice_number": prior[2],
                        "offline_uuid": invoice["offline_uuid"], "duplicate": True}
            require_branch(conn, invoice["branch_id"])
            original_user = conn.execute("SELECT id FROM users WHERE id=%s AND branch_id=%s", (invoice["user_id"], invoice["branch_id"])).fetchone()
            if not original_user:
                conn.rollback()
                raise HTTPException(409, "Invoice user is not assigned to the branch")
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (tenant + ":invoice-number:" + str(invoice["branch_id"]) + ":" + invoice["invoice_number"],))
            number_conflict = conn.execute("SELECT id FROM invoices WHERE branch_id=%s AND invoice_number=%s", (invoice["branch_id"], invoice["invoice_number"])).fetchone()
            if number_conflict:
                conn.rollback()
                raise HTTPException(409, "Invoice number already exists")
            invoice_id = conn.execute("""INSERT INTO invoices
                (branch_id,user_id,customer_name,customer_phone,total_amount,payment_method,notes,shift_status,
                 offline_uuid,invoice_number,shift_uuid,source_device_id,sold_at,sync_generation,created_at)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,COALESCE(%s::timestamp,CURRENT_TIMESTAMP))
                RETURNING id""", (invoice["branch_id"], invoice["user_id"], invoice["customer_name"], invoice["customer_phone"],
                float(invoice["total"]), invoice["payment_method"], json.dumps(invoice["notes"], ensure_ascii=False, separators=(",", ":")),
                invoice["shift_status"], invoice["offline_uuid"], invoice["invoice_number"], invoice["shift_uuid"],
                invoice["source_device_id"], invoice["sold_at"] or None, invoice["sync_generation"], invoice["created_at"] or None)).fetchone()[0]
            for item_id, requested in sorted(invoice["quantities"].items()):
                item = conn.execute("SELECT id FROM items WHERE id=%s AND branch_id=%s FOR UPDATE", (item_id, invoice["branch_id"])).fetchone()
                if not item:
                    conn.rollback()
                    raise HTTPException(409, "Invoice item is not in the branch snapshot")
                batches = conn.execute("""SELECT id,remaining_quantity FROM inventory_batches
                    WHERE item_id=%s AND branch_id=%s AND COALESCE(remaining_quantity,0)>0
                      AND (expiry_date IS NULL OR expiry_date>=CURRENT_DATE)
                    ORDER BY CASE WHEN expiry_date IS NULL THEN 1 ELSE 0 END,expiry_date,received_date,id FOR UPDATE""", (item_id, invoice["branch_id"])).fetchall()
                remaining = requested
                for batch_id, available_value in batches:
                    if remaining <= 0:
                        break
                    available = max(Decimal(0), Decimal(str(available_value or 0)))
                    take = min(available, remaining)
                    if take:
                        conn.execute("UPDATE inventory_batches SET remaining_quantity=remaining_quantity-%s WHERE id=%s", (float(take), batch_id))
                        remaining -= take
                conn.execute("UPDATE items SET quantity=COALESCE(quantity,0)-%s WHERE id=%s AND branch_id=%s", (float(requested), item_id, invoice["branch_id"]))
            is_credit = invoice["payment_method"] == "آجل (على الحساب)"
            if is_credit and (invoice["customer_id"] or invoice["customer_phone"]):
                if invoice["customer_id"]:
                    customer = conn.execute("SELECT id FROM customers WHERE id=%s FOR UPDATE", (invoice["customer_id"],)).fetchone()
                    if customer and invoice["customer_phone"]:
                        phone_match = conn.execute("SELECT id FROM customers WHERE phone=%s", (invoice["customer_phone"],)).fetchone()
                        if phone_match and int(phone_match[0]) != int(customer[0]):
                            conn.rollback()
                            raise HTTPException(409, "Credit customer identity does not match")
                else:
                    customer = conn.execute("SELECT id FROM customers WHERE phone=%s FOR UPDATE", (invoice["customer_phone"],)).fetchone()
                if customer:
                    conn.execute("UPDATE customers SET customer_name=%s,balance=COALESCE(balance,0)+%s,total_purchases=COALESCE(total_purchases,0)+%s WHERE id=%s", (invoice["customer_name"], float(invoice["total"]), float(invoice["total"]), customer[0]))
                else:
                    conn.rollback()
                    raise HTTPException(409, "Credit customer is not present in the branch database")
            elif is_credit:
                conn.rollback()
                raise HTTPException(409, "Credit invoice has no customer identity")
            elif invoice["customer_phone"]:
                conn.execute("INSERT INTO customers(customer_name,phone,total_purchases,balance) VALUES(%s,%s,0,0) ON CONFLICT(phone) DO UPDATE SET customer_name=EXCLUDED.customer_name", (invoice["customer_name"], invoice["customer_phone"]))
            conn.execute("""INSERT INTO sherif_sync_invoice_receipts
                (tenant_id,offline_uuid,payload_hash,branch_id,sync_generation,remote_invoice_id,invoice_number,total_amount)
                VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""", (tenant, invoice["offline_uuid"], invoice["payload_hash"], invoice["branch_id"],
                invoice["sync_generation"], invoice_id, invoice["invoice_number"], invoice["total"]))
            conn.commit()
            return {"remote_invoice_id": int(invoice_id), "invoice_number": invoice["invoice_number"],
                    "offline_uuid": invoice["offline_uuid"], "duplicate": False}
        except HTTPException:
            conn.rollback()
            raise
        except Exception:
            conn.rollback()
            raise HTTPException(503, "Invoice sync unavailable; local invoice remains queued") from None

    return app

import unittest
import uuid

from sherif_cloud_identity import (
    ExistingNumericBusinessData,
    client_numeric_identity,
    link_existing_numeric_identity,
    provision_numeric_identity,
)


class _MemoryIdentityConnection:
    def __init__(self, branch_rows=(), user_rows=(), cloud_rows=()):
        self.branches = list(branch_rows)
        self.users = list(user_rows)
        self.cloud_rows = list(cloud_rows)
        self.bridge = []

    def execute(self, sql, params=()):
        query = " ".join(sql.lower().split())
        if query.startswith(("create table", "create unique")):
            return _Rows()
        if query.startswith("select 1 from branches"):
            return _Rows([(1,)] if self.branches else [])
        if query.startswith("select 1 from users"):
            return _Rows([(1,)] if self.users else [])
        if query.startswith("insert into branches"):
            row = (7, params[0], params[1], True)
            self.branches.append(row)
            return _Rows([(7,)])
        if query.startswith("insert into users"):
            row = (12, 7, True, params[0], "Super_Admin", params[1])
            self.users.append(row)
            return _Rows([(12,)])
        if query.startswith("insert into sherif_identity_bridge"):
            kind = "branch" if "'branch'" in query else "user"
            self.bridge.append((str(params[0]), kind, str(params[1]), int(params[2])))
            return _Rows()
        if query.startswith("select identity_type,numeric_id from sherif_identity_bridge"):
            org, user_id, branch_id = map(str, params)
            return _Rows([(kind, number) for o, kind, cloud, number in self.bridge
                          if o == org and ((kind == "user" and cloud == user_id) or (kind == "branch" and cloud == branch_id))])
        if query.startswith("select b.name,u.username,u.role,u.active,b.active"):
            org, branch, user = map(str, params)
            return _Rows([(row[3], row[4], row[5], row[6], row[7]) for row in self.cloud_rows
                          if row[0:3] == (org, branch, user)])
        if query.startswith("select branch_name,is_active from branches"):
            row = next((b for b in self.branches if b[0] == params[0]), None)
            return _Rows([(row[1], row[3])] if row else [])
        if query.startswith("select username,role,branch_id,is_active from users"):
            row = next((u for u in self.users if u[0] == params[0]), None)
            return _Rows([(row[3], row[4], row[1], row[2])] if row else [])
        if query.startswith("select identity_type,cloud_id,numeric_id from sherif_identity_bridge"):
            org, user_uuid, user_id, branch_uuid, branch_id = map(str, params)
            return _Rows([(kind, cloud, number) for o, kind, cloud, number in self.bridge
                          if o == org and ((kind == "user" and (cloud == user_uuid or str(number) == user_id))
                                           or (kind == "branch" and (cloud == branch_uuid or str(number) == branch_id)))])
        if query.startswith("select branch_id,is_active from users"):
            row = next((u for u in self.users if u[0] == params[0]), None)
            return _Rows([(row[1], row[2])] if row else [])
        if query.startswith("select is_active from branches"):
            row = next((b for b in self.branches if b[0] == params[0]), None)
            return _Rows([(row[3],)] if row else [])
        raise AssertionError("Unexpected SQL: " + query)


class _Rows:
    def __init__(self, rows=()):
        self.rows = list(rows)

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows


class IdentityBridgeTests(unittest.TestCase):
    def test_new_empty_business_database_gets_explicit_sequence_allocated_mapping(self):
        connection = _MemoryIdentityConnection()
        organization, branch, user = (str(uuid.uuid4()) for _ in range(3))
        ids = provision_numeric_identity(connection, organization, branch, user, "admin", "فرع اختبار", "pbkdf2_sha256$310000$" + "11" * 16 + "$" + "22" * 32)
        self.assertEqual(ids, {"branch_id": 7, "user_id": 12})
        self.assertEqual(len(connection.bridge), 2)
        self.assertEqual(client_numeric_identity(connection, organization, {"id": user, "branch_id": branch}), {
            "id": 12, "branch_id": 7, "identity_id": user, "branch_identity_id": branch,
        })

    def test_existing_numeric_records_are_never_guessed_or_reassigned(self):
        connection = _MemoryIdentityConnection(branch_rows=[(7, "Existing", "فرع", True)])
        with self.assertRaises(ExistingNumericBusinessData):
            provision_numeric_identity(connection, str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4()), "admin", "Existing", "hash")
        self.assertEqual(len(connection.branches), 1)
        self.assertFalse(connection.bridge)

    def test_uuid_identity_without_bridge_is_rejected_even_if_numeric_ids_coincide(self):
        connection = _MemoryIdentityConnection(branch_rows=[(7, "Branch", "فرع", True)], user_rows=[(12, 7, True, "admin", "Super_Admin", "hash")])
        with self.assertRaisesRegex(ValueError, "Explicit numeric identity mapping required"):
            client_numeric_identity(connection, str(uuid.uuid4()), {"id": str(uuid.uuid4()), "branch_id": str(uuid.uuid4())})

    def test_existing_rows_are_linked_only_after_explicit_full_identity_match(self):
        organization, branch, user = (str(uuid.uuid4()) for _ in range(3))
        connection = _MemoryIdentityConnection(
            branch_rows=[(7, "Branch", "فرع", True)],
            user_rows=[(12, 7, True, "admin", "Super_Admin", "hash")],
            cloud_rows=[(organization, branch, user, "Branch", "admin", "Super_Admin", True, True)],
        )
        result = link_existing_numeric_identity(connection, organization, branch, user, 7, 12)
        self.assertTrue(result["linked"])
        self.assertEqual(client_numeric_identity(connection, organization, {"id": user, "branch_id": branch})["id"], 12)

    def test_existing_rows_with_any_identity_mismatch_are_not_linked(self):
        organization, branch, user = (str(uuid.uuid4()) for _ in range(3))
        connection = _MemoryIdentityConnection(
            branch_rows=[(7, "Branch", "فرع", True)],
            user_rows=[(12, 7, True, "admin", "Super_Admin", "hash")],
            cloud_rows=[(organization, branch, user, "Other branch", "admin", "Super_Admin", True, True)],
        )
        with self.assertRaisesRegex(ValueError, "do not match"):
            link_existing_numeric_identity(connection, organization, branch, user, 7, 12)
        self.assertFalse(connection.bridge)


if __name__ == "__main__":
    unittest.main()

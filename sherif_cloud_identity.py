"""PostgreSQL tenant identity storage; no schema is installed automatically.

Not connected to the UI: deployment and authentication controls require a
real isolated PostgreSQL integration test before activation.
"""
import uuid
from sherif_local_identity import password_hash, password_matches

SCHEMA = """
CREATE TABLE IF NOT EXISTS sherif_organizations (
    id UUID PRIMARY KEY, name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 120),
    business_type TEXT NOT NULL DEFAULT '', created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sherif_branches (
    id UUID PRIMARY KEY, organization_id UUID NOT NULL REFERENCES sherif_organizations(id),
    name TEXT NOT NULL CHECK (length(name) BETWEEN 1 AND 120), active BOOLEAN NOT NULL DEFAULT TRUE,
    UNIQUE (organization_id, id), UNIQUE (organization_id, name)
);
CREATE TABLE IF NOT EXISTS sherif_users (
    id UUID PRIMARY KEY, organization_id UUID NOT NULL REFERENCES sherif_organizations(id),
    branch_id UUID NOT NULL, username TEXT NOT NULL CHECK (length(username) BETWEEN 1 AND 100),
    password_hash TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN
      ('Super_Admin', 'Admin', 'Manager', 'Supervisor', 'Cashier')),
    active BOOLEAN NOT NULL DEFAULT TRUE, UNIQUE (organization_id, username), UNIQUE (organization_id, id),
    FOREIGN KEY (organization_id, branch_id) REFERENCES sherif_branches(organization_id, id)
);
CREATE TABLE IF NOT EXISTS sherif_permissions (
    organization_id UUID NOT NULL, user_id UUID NOT NULL,
    permission TEXT NOT NULL CHECK (length(permission) BETWEEN 1 AND 100),
    PRIMARY KEY (organization_id, user_id, permission),
    FOREIGN KEY (organization_id, user_id) REFERENCES sherif_users(organization_id, id)
);
CREATE TABLE IF NOT EXISTS sherif_identity_bridge (
    organization_id UUID NOT NULL REFERENCES sherif_organizations(id),
    identity_type TEXT NOT NULL CHECK (identity_type IN ('branch','user')),
    cloud_id UUID NOT NULL,
    numeric_id INTEGER NOT NULL CHECK (numeric_id > 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (organization_id, identity_type, cloud_id),
    UNIQUE (organization_id, identity_type, numeric_id)
);
"""


class ExistingNumericBusinessData(ValueError):
    """Do not infer identity mappings from names or coincident numeric IDs."""


def _clean(value, limit):
    value = str(value or '').strip()
    if not value or len(value) > limit:
        raise ValueError('Invalid identity field')
    return value


def install_schema(connection):
    """Install missing tables atomically; requires an explicitly supplied connection."""
    with connection:
        with connection.cursor() as cursor:
            cursor.execute(SCHEMA)


def provision_organization(connection, name, activity, branch, username, pin):
    """Create one organization, branch and administrator in one transaction."""
    name, branch, username = _clean(name, 120), _clean(branch, 120), _clean(username, 100)
    activity = str(activity or '').strip()
    if len(activity) > 120:
        raise ValueError('Invalid activity')
    hashed = password_hash(pin)
    org_id, branch_id, user_id = (str(uuid.uuid4()) for _ in range(3))
    with connection:
        with connection.cursor() as cursor:
            cursor.execute('INSERT INTO sherif_organizations (id,name,business_type) VALUES (%s,%s,%s)', (org_id,name,activity))
            cursor.execute('INSERT INTO sherif_branches (id,organization_id,name) VALUES (%s,%s,%s)', (branch_id,org_id,branch))
            cursor.execute('INSERT INTO sherif_users (id,organization_id,branch_id,username,password_hash,role) VALUES (%s,%s,%s,%s,%s,%s)', (user_id,org_id,branch_id,username,hashed,'Super_Admin'))
    return {'organization_id': org_id, 'branch_id': branch_id, 'user_id': user_id}


def authenticate(connection, organization_id, username, pin):
    """Resolve a user only inside an explicit organization and active branch."""
    try:
        organization_id = str(uuid.UUID(str(organization_id)))
        username = _clean(username, 100)
    except (ValueError, TypeError, AttributeError):
        return None
    with connection:
        with connection.cursor() as cursor:
            cursor.execute("""SELECT u.id, u.username, u.password_hash, u.role, u.branch_id
              FROM sherif_users u JOIN sherif_branches b
              ON b.id=u.branch_id AND b.organization_id=u.organization_id
              WHERE u.organization_id=%s AND u.username=%s AND u.active AND b.active""",
              (organization_id, username))
            row = cursor.fetchone()
    if not row or not password_matches(pin, row[2]):
        return None
    return {'id': str(row[0]), 'username': row[1], 'role': row[3],
            'branch_id': str(row[4]), 'organization_id': organization_id}


def provision_numeric_identity(connection, organization_id, branch_id, user_id, username, branch_name, password_hash_value):
    """Create the legacy numeric projection only in an empty business identity schema.

    UUIDs remain canonical in sherif_* tables. Numeric IDs are allocated by the
    existing PostgreSQL sequences and explicitly linked in sherif_identity_bridge.
    Existing rows are never matched by name or ID and cause a fail-closed conflict.
    Caller owns the transaction.
    """
    organization_id = str(uuid.UUID(str(organization_id)))
    branch_id = str(uuid.UUID(str(branch_id)))
    user_id = str(uuid.UUID(str(user_id)))
    connection.execute("""CREATE TABLE IF NOT EXISTS branches(
        id SERIAL PRIMARY KEY, branch_name TEXT UNIQUE NOT NULL,
        branch_type TEXT DEFAULT 'فرع', location TEXT, is_active INTEGER DEFAULT 1)""")
    connection.execute("""CREATE TABLE IF NOT EXISTS users(
        id SERIAL PRIMARY KEY, username TEXT NOT NULL, phone TEXT, password TEXT NOT NULL,
        role TEXT NOT NULL, branch_id INTEGER REFERENCES branches(id) ON DELETE SET NULL,
        allowed_branches TEXT DEFAULT 'ALL', custom_permissions TEXT DEFAULT '', is_active INTEGER DEFAULT 1)""")
    try:
        if connection.execute("SELECT 1 FROM branches LIMIT 1").fetchone() or connection.execute("SELECT 1 FROM users LIMIT 1").fetchone():
            raise ExistingNumericBusinessData("Existing numeric branch/user rows need an explicit verified identity mapping")
        branch_row = connection.execute("INSERT INTO branches(branch_name,branch_type,is_active) VALUES(%s,%s,1) RETURNING id", (branch_name, 'فرع')).fetchone()
        numeric_branch_id = int(branch_row[0])
        user_row = connection.execute("""INSERT INTO users(username,password,role,branch_id,is_active,allowed_branches,custom_permissions)
            VALUES(%s,%s,'Super_Admin',%s,1,'ALL','') RETURNING id""", (username, password_hash_value, numeric_branch_id)).fetchone()
        numeric_user_id = int(user_row[0])
        connection.execute("INSERT INTO sherif_identity_bridge(organization_id,identity_type,cloud_id,numeric_id) VALUES(%s,'branch',%s,%s)", (organization_id, branch_id, numeric_branch_id))
        connection.execute("INSERT INTO sherif_identity_bridge(organization_id,identity_type,cloud_id,numeric_id) VALUES(%s,'user',%s,%s)", (organization_id, user_id, numeric_user_id))
        return {'branch_id': numeric_branch_id, 'user_id': numeric_user_id}
    except ExistingNumericBusinessData:
        raise


def client_numeric_identity(connection, organization_id, actor):
    """Return the existing Windows/legacy numeric contract only via explicit bridge rows."""
    try:
        organization_id = str(uuid.UUID(str(organization_id)))
        user_uuid = str(uuid.UUID(str(actor['id'])))
        branch_uuid = str(uuid.UUID(str(actor['branch_id'])))
    except (ValueError, TypeError, KeyError, AttributeError):
        try:
            return {'id': int(actor['id']), 'branch_id': int(actor['branch_id']),
                    'identity_id': str(actor['id']), 'branch_identity_id': str(actor['branch_id'])}
        except (ValueError, TypeError, KeyError, AttributeError):
            raise ValueError('Explicit numeric identity mapping required') from None
    rows = connection.execute("""SELECT identity_type,numeric_id FROM sherif_identity_bridge
        WHERE organization_id=%s AND ((identity_type='user' AND cloud_id=%s) OR (identity_type='branch' AND cloud_id=%s))""", (organization_id, user_uuid, branch_uuid)).fetchall()
    mapped = {row[0]: int(row[1]) for row in rows}
    if set(mapped) != {'user','branch'}:
        raise ValueError('Explicit numeric identity mapping required')
    legacy_user = connection.execute('SELECT branch_id,is_active FROM users WHERE id=%s', (mapped['user'],)).fetchone()
    legacy_branch = connection.execute('SELECT is_active FROM branches WHERE id=%s', (mapped['branch'],)).fetchone()
    if (not legacy_user or not legacy_branch or not legacy_user[1] or not legacy_branch[0]
            or int(legacy_user[0] or 0) != mapped['branch']):
        raise ValueError('Numeric identity bridge is inconsistent')
    return {'id': mapped['user'], 'branch_id': mapped['branch'],
            'identity_id': user_uuid, 'branch_identity_id': branch_uuid}


def lookup_numeric_identity(connection, organization_id, user_uuid, branch_uuid):
    try:
        return client_numeric_identity(connection, organization_id,
            {'id': user_uuid, 'branch_id': branch_uuid})
    except ValueError:
        return None


def link_existing_numeric_identity(connection, organization_id, branch_uuid, user_uuid, numeric_branch_id, numeric_user_id):
    """Explicit, insert-only bridge for existing rows; never infer from names/IDs."""
    organization_id = str(uuid.UUID(str(organization_id)))
    branch_uuid = str(uuid.UUID(str(branch_uuid)))
    user_uuid = str(uuid.UUID(str(user_uuid)))
    if type(numeric_branch_id) is not int or numeric_branch_id <= 0 or type(numeric_user_id) is not int or numeric_user_id <= 0:
        raise ValueError('Positive numeric identities are required')
    cloud = connection.execute("""SELECT b.name,u.username,u.role,u.active,b.active
        FROM sherif_users u JOIN sherif_branches b ON b.id=u.branch_id AND b.organization_id=u.organization_id
        WHERE u.organization_id=%s AND b.id=%s AND u.id=%s""", (organization_id, branch_uuid, user_uuid)).fetchone()
    numeric_branch = connection.execute("SELECT branch_name,is_active FROM branches WHERE id=%s", (numeric_branch_id,)).fetchone()
    numeric_user = connection.execute("SELECT username,role,branch_id,is_active FROM users WHERE id=%s", (numeric_user_id,)).fetchone()
    if (not cloud or not numeric_branch or not numeric_user or not cloud[3] or not cloud[4]
            or not numeric_branch[1] or not numeric_user[3]
            or int(numeric_user[2] or 0) != numeric_branch_id
            or str(cloud[0]).strip() != str(numeric_branch[0]).strip()
            or str(cloud[1]).strip().casefold() != str(numeric_user[0]).strip().casefold()
            or str(cloud[2]) != str(numeric_user[1])):
        raise ValueError('Explicit identity rows do not match an active user and branch')
    existing = connection.execute("""SELECT identity_type,cloud_id,numeric_id FROM sherif_identity_bridge
        WHERE organization_id=%s AND ((identity_type='user' AND (cloud_id=%s OR numeric_id=%s))
        OR (identity_type='branch' AND (cloud_id=%s OR numeric_id=%s)))""",
        (organization_id, user_uuid, numeric_user_id, branch_uuid, numeric_branch_id)).fetchall()
    current = {(row[0], str(row[1])): int(row[2]) for row in existing}
    for kind, cloud_id, numeric_id in (('branch', branch_uuid, numeric_branch_id), ('user', user_uuid, numeric_user_id)):
        cloud_value = current.get((kind, cloud_id))
        if cloud_value is not None and cloud_value != numeric_id:
            raise ValueError('Identity is already linked to a different numeric record')
        if any(row[0] == kind and int(row[2]) == numeric_id and str(row[1]) != cloud_id for row in existing):
            raise ValueError('Numeric record is already linked to another Cloud identity')
    if ('branch', branch_uuid) not in current:
        connection.execute("INSERT INTO sherif_identity_bridge(organization_id,identity_type,cloud_id,numeric_id) VALUES(%s,'branch',%s,%s)", (organization_id, branch_uuid, numeric_branch_id))
    if ('user', user_uuid) not in current:
        connection.execute("INSERT INTO sherif_identity_bridge(organization_id,identity_type,cloud_id,numeric_id) VALUES(%s,'user',%s,%s)", (organization_id, user_uuid, numeric_user_id))
    return {'branch_id': numeric_branch_id, 'user_id': numeric_user_id, 'linked': True}

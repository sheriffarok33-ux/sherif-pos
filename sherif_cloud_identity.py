"""Persistent Online identity and tenant binding for SHERIF PostgreSQL.

Each company deployment must use its own database URL. Tenant metadata and the
operational tables live in that database; Windows remains on its local SQLite.
"""
import uuid
from sherif_local_identity import password_hash, password_matches

SCHEMA = 
CREATE TABLE IF NOT EXISTS sidebar_menu_order (
    config_key TEXT PRIMARY KEY, config_value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sherif_cloud_tenant (
    singleton BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (singleton),
    organization_id UUID NOT NULL UNIQUE REFERENCES sherif_organizations(id),
    setup_complete BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
ALTER TABLE branches ADD COLUMN IF NOT EXISTS is_active INTEGER NOT NULL DEFAULT 1;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS invoice_number TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS sold_at TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS source_device_id TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS offline_uuid TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS sync_status TEXT NOT NULL DEFAULT 'synced';
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS remote_invoice_id BIGINT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS sync_error TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS shift_uuid TEXT;
ALTER TABLE invoices ADD COLUMN IF NOT EXISTS local_shift_number INTEGER;
ALTER TABLE sherif_branches ADD COLUMN IF NOT EXISTS app_branch_id BIGINT;
ALTER TABLE sherif_users ADD COLUMN IF NOT EXISTS app_user_id BIGINT;
CREATE TABLE IF NOT EXISTS shift_closures (
    id BIGSERIAL PRIMARY KEY, branch_id INTEGER NOT NULL REFERENCES branches(id),
    shift_date TEXT NOT NULL, shift_number INTEGER NOT NULL,
    gross_sales DOUBLE PRECISION DEFAULT 0, net_sales DOUBLE PRECISION DEFAULT 0,
    cash_amount DOUBLE PRECISION DEFAULT 0, card_amount DOUBLE PRECISION DEFAULT 0,
    transfer_amount DOUBLE PRECISION DEFAULT 0, credit_amount DOUBLE PRECISION DEFAULT 0,
    other_amount DOUBLE PRECISION DEFAULT 0, status TEXT DEFAULT 'closed',
    closed_by INTEGER REFERENCES users(id), closed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    notes TEXT, shift_uuid TEXT, device_id TEXT,
    UNIQUE(branch_id, shift_date, shift_number)
);
CREATE INDEX IF NOT EXISTS idx_shift_closures_branch_number ON shift_closures(branch_id, shift_number);
CREATE TABLE IF NOT EXISTS treasuries (
    id BIGSERIAL PRIMARY KEY, treasury_name TEXT NOT NULL UNIQUE,
    treasury_type TEXT NOT NULL DEFAULT 'branch', branch_id INTEGER REFERENCES branches(id),
    is_active INTEGER NOT NULL DEFAULT 1, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS treasury_movements (
    id BIGSERIAL PRIMARY KEY, treasury_id BIGINT NOT NULL REFERENCES treasuries(id),
    movement_type TEXT NOT NULL, amount DOUBLE PRECISION NOT NULL,
    voucher_no TEXT, description TEXT, user_id INTEGER REFERENCES users(id),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, branch_id INTEGER REFERENCES branches(id),
    payment_method TEXT, movement_date TEXT, source_type TEXT, source_ref TEXT
);
"""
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
"""


def _clean(value, limit):
    value = str(value or '').strip()
    if not value or len(value) > limit:
        raise ValueError('Invalid identity field')
    return value


def install_schema(connection):
    """Idempotently add only missing Online identity columns and tables."""
    cursor = connection.cursor()
    try:
        cursor.execute(SCHEMA)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


def classify_setup_state(has_tenant, user_count, branch_count, company_name, business_count=0):
    if has_tenant:
        return 'ready'
    return 'existing' if (int(user_count or 0) or int(branch_count or 0)
                          or int(business_count or 0) or str(company_name or '').strip()) else 'empty'


def cloud_setup_state(connection):
    """Return empty, ready, or existing; connection errors must propagate."""
    cursor = connection.cursor()
    try:
        cursor.execute("SELECT organization_id FROM sherif_cloud_tenant WHERE singleton=TRUE")
        tenant = cursor.fetchone()
        if tenant:
            return 'ready'
        cursor.execute("SELECT COUNT(*) FROM users")
        users = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM branches")
        branches = cursor.fetchone()[0]
        cursor.execute("SELECT setting_value FROM app_settings WHERE setting_key='company_name'")
        company = cursor.fetchone()
        cursor.execute("SELECT (SELECT COUNT(*) FROM items) + (SELECT COUNT(*) FROM invoices)")
        business_count = cursor.fetchone()[0]
        return classify_setup_state(False, users, branches, company[0] if company else '', business_count)
    finally:
        cursor.close()


def provision_cloud_company(connection, name, activity, branch, username, pin):
    """Create the tenant binding, initial branch/admin, and company settings atomically."""
    name = _clean(name, 120)
    branch = _clean(branch, 120)
    username = _clean(username, 100)
    activity = str(activity or '').strip()
    if len(activity) > 120:
        raise ValueError('Invalid activity')
    from sherif_local_identity import password_hash
    hashed = password_hash(pin)
    if cloud_setup_state(connection) != 'empty':
        raise ValueError('قاعدة Online تحتوي تهيئة أو بيانات سابقة؛ لم يتم تغييرها.')
    org_id, cloud_branch_id, cloud_user_id = (str(uuid.uuid4()) for _ in range(3))
    cursor = connection.cursor()
    try:
        cursor.execute(
            'INSERT INTO sherif_organizations (id,name,business_type) VALUES (%s,%s,%s)',
            (org_id, name, activity))
        cursor.execute(
            'INSERT INTO branches (branch_name,branch_type,is_active) VALUES (%s,%s,1) RETURNING id',
            (branch, 'branch'))
        app_branch_id = int(cursor.fetchone()[0])
        cursor.execute(
            'INSERT INTO sherif_branches (id,organization_id,name,app_branch_id) VALUES (%s,%s,%s,%s)',
            (cloud_branch_id, org_id, branch, app_branch_id))
        cursor.execute(
            """INSERT INTO users (username,password,role,branch_id,allowed_branches,custom_permissions,is_active)
               VALUES (%s,%s,'Super_Admin',%s,'ALL','',1) RETURNING id""",
            (username, hashed, app_branch_id))
        app_user_id = int(cursor.fetchone()[0])
        cursor.execute(
            """INSERT INTO sherif_users
               (id,organization_id,branch_id,username,password_hash,role,app_user_id)
               VALUES (%s,%s,%s,%s,%s,'Super_Admin',%s)""",
            (cloud_user_id, org_id, cloud_branch_id, username, hashed, app_user_id))
        cursor.execute(
            'INSERT INTO sherif_cloud_tenant (singleton,organization_id,setup_complete) VALUES (TRUE,%s,TRUE)',
            (org_id,))
        cursor.execute(
            """INSERT INTO app_settings(setting_key,setting_value)
               VALUES ('company_name',%s),('business_type',%s)
               ON CONFLICT(setting_key) DO UPDATE SET setting_value=EXCLUDED.setting_value,
                 updated_at=CURRENT_TIMESTAMP""",
            (name, activity))
        connection.commit()
        return {'organization_id': org_id, 'branch_id': app_branch_id, 'user_id': app_user_id}
    except Exception:
        connection.rollback()
        raise
    finally:
        cursor.close()


def authenticate_online_user(connection, username, password):
    """Authenticate only against this deployment's PostgreSQL database."""
    username = str(username or '').strip()
    if not username or len(username) > 100 or not isinstance(password, str) or not password:
        return None
    cursor = connection.cursor()
    try:
        cursor.execute(
            """SELECT u.id,u.username,u.password,u.role,u.branch_id,u.is_active,
                      b.branch_name,b.is_active
               FROM users u LEFT JOIN branches b ON b.id=u.branch_id
               WHERE u.username=%s ORDER BY u.id LIMIT 2""",
            (username,))
        rows = cursor.fetchall()
    finally:
        cursor.close()
    if len(rows) != 1:
        return None
    row = rows[0]
    if not row[5] or (row[4] is not None and (not row[7] or not row[6])):
        return None
    from sherif_local_identity import password_matches
    import hmac
    stored = str(row[2] or '')
    valid = password_matches(password, stored) if stored.startswith('pbkdf2_sha256
    return {
        'id': int(row[0]), 'username': row[1], 'role': row[3],
        'branch_id': int(row[4]) if row[4] is not None else None,
        'branch_name': row[6] or '',
        '_authenticated_online': True,
        '_authenticated_cloud': True,
    }


def cloud_branch_for_session(connection, user_id, branch_id=None):
    """Resolve only a branch allowed by the authenticated account in this database."""
    cursor = connection.cursor()
    try:
        cursor.execute(
            "SELECT role,branch_id,is_active FROM users WHERE id=%s",
            (int(user_id),))
        actor = cursor.fetchone()
        if not actor or not actor[2]:
            return None
        role, assigned = actor[0], actor[1]
        if role not in ('Super_Admin', 'Admin', 'Manager') and assigned is not None:
            branch_id = assigned
        elif branch_id is None:
            branch_id = assigned
        if branch_id is not None:
            cursor.execute(
                "SELECT id,branch_name FROM branches WHERE id=%s AND is_active=1",
                (int(branch_id),))
        else:
            cursor.execute(
                "SELECT id,branch_name FROM branches WHERE is_active=1 ORDER BY id LIMIT 1")
        row = cursor.fetchone()
        return {'branch_id': int(row[0]), 'branch_name': row[1], 'device_number': 'Online'} if row else None
    finally:
        cursor.close()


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
) else (
        bool(stored) and hmac.compare_digest(password.encode('utf-8'), stored.encode('utf-8')))
    if not valid:
        return None
    from control_services import account_login_allowed
    if not account_login_allowed(connection, int(row[0])):
        return None
    return {
        'id': int(row[0]), 'username': row[1], 'role': row[3],
        'branch_id': int(row[4]) if row[4] is not None else None,
        'branch_name': row[6] or '',
        '_authenticated_online': True,
        '_authenticated_cloud': True,
    }


def cloud_branch_for_session(connection, user_id, branch_id=None):
    """Resolve branch context from the authenticated account in the same tenant DB."""
    cursor = connection.cursor()
    try:
        if branch_id is not None:
            cursor.execute("SELECT id,branch_name FROM branches WHERE id=%s AND is_active=1", (int(branch_id),))
        else:
            cursor.execute("SELECT id,branch_name FROM branches WHERE is_active=1 ORDER BY id LIMIT 1")
        row = cursor.fetchone()
        return {'branch_id': int(row[0]), 'branch_name': row[1], 'device_number': 'Online'} if row else None
    finally:
        cursor.close()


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

"""Short-lived helpers for SHERIF workstation credentials on the customer API."""
import hashlib
import hmac
import secrets
import uuid


def issue_device_token():
    token = secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode("ascii")).hexdigest()


def authenticate_device(conn, headers, expected_branch=None):
    """Return a registered active device only when its stored token hash matches."""
    raw_id = str(headers.get("x-device-id") or "")
    token = str(headers.get("x-device-token") or "")
    try:
        device_id = str(uuid.UUID(raw_id))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Device authentication required") from None
    if not token.isascii() or not 32 <= len(token) <= 256:
        raise ValueError("Device authentication required")
    row = conn.execute("""SELECT branch_id,is_active,token_hash
        FROM branch_devices WHERE device_id=%s""", (device_id,)).fetchone()
    if not row or not bool(row[1]) or not row[2]:
        raise ValueError("Device registration invalid")
    if not hmac.compare_digest(str(row[2]).lower(), hashlib.sha256(token.encode("ascii")).hexdigest()):
        raise ValueError("Device registration invalid")
    branch_id = int(row[0])
    if expected_branch is not None and branch_id != int(expected_branch):
        raise ValueError("Device branch mismatch")
    return {"device_id": device_id, "branch_id": branch_id}

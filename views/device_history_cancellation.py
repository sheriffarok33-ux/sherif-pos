"""Branch scope checks used before direct online document operations."""

def bind_branch(conn,branch_id):
    try: branch=int(branch_id)
    except (TypeError,ValueError): raise ValueError('Invalid branch') from None
    if branch<=0: raise ValueError('Invalid branch')
    row=conn.execute('SELECT id,is_active FROM branches WHERE id=?',(branch,)).fetchone()
    if not row or not row[1]: raise ValueError('Branch is not active')
    # This marker is informational for the shared tenant-scoped connection;
    # authorization is still checked against the active user on each call.
    try: conn._sherif_branch_scope=branch
    except Exception: pass
    return branch

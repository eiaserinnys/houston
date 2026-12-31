import time


def record(
    db, action, actor, resource="", reason="requested", outcome="ok", provider="runpod"
):
    db.execute(
        "insert into audit_events values(NULL,?,?,?,?,?,?,?)",
        (time.time(), provider, action, resource, actor, reason, outcome),
    )


def query(
    db, provider=None, action=None, resource_id=None, actor=None, since=0, limit=100
):
    filters = {
        k: v
        for k, v in {
            "provider": provider,
            "action": action,
            "resource_id": resource_id,
            "actor": actor,
        }.items()
        if v
    }
    sql = (
        "select * from audit_events where at>=?"
        + "".join(f" and {k}=?" for k in filters)
        + " order by id desc limit ?"
    )
    return [dict(r) for r in db.execute(sql, (since, *filters.values(), limit))]

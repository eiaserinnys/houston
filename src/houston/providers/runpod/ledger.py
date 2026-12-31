import json

from fastapi import HTTPException


def replay(db, user, key, payload):
    if not key:
        return
    row = db.execute(
        "select * from operations where actor=? and key=?", (user.token_id, key)
    ).fetchone()
    if row:
        if row["payload"] != payload:
            raise HTTPException(409, "payload_mismatch")
        if not row["result"]:
            raise HTTPException(409, "in_progress")
        return json.loads(row["result"])


def active(db, id):
    row = db.execute(
        "select * from runpod_leases where pod_id=? and state='active'", (id,)
    ).fetchone()
    return dict(row) if row else None


def pod(db, id):
    r = db.execute("select * from runpod_pods where id=?", (id,)).fetchone()
    if not r:
        raise HTTPException(404, "unknown_pod")
    return dict(r)


def assign(db, id, user, now, minutes, reused, key):
    p = pod(db, id)
    expires = min(now + minutes * 60, p["created"] + p["lifetime"] - 300)
    db.execute(
        "update runpod_pods set state='leased',idle_until=NULL where id=?", (id,)
    )
    db.execute(
        "insert into runpod_leases values(NULL,? ,?,'active',?)",
        (id, user.token_id, expires),
    )
    result = {"pod_id": id, "expires_at": expires, "reused": reused, "mode": p["mode"]}
    if key:
        db.execute(
            "update operations set result=? where actor=? and key=?",
            (json.dumps(result), user.token_id, key),
        )
    return result

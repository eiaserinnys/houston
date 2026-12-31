import json
import uuid

from fastapi import HTTPException

from ...core.db import transaction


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


def forget(db, name):
    db.execute("delete from runpod_slot_reservations where name=?", (name,))
    db.execute(
        "delete from operations where reservation_name=? and result is null", (name,)
    )


def recover(pool, snaps, now):
    db = pool.db
    with transaction(db):
        for name, at in db.execute(
            "select name,at from runpod_slot_reservations where at<=?", (now - 90,)
        ).fetchall():
            for id, snap in snaps.items():
                if snap.get("name") == name:
                    db.execute(
                        "insert into runpod_pods(id,name,state,created,lifetime,rate) values(?,?,'rollback',?,?,?) on conflict(id) do nothing",
                        (id, name, at, pool.cfg.lifetime, pool.remote[id]),
                    )
            forget(db, name)


def assign(db, id, user, now, args, reused, key, snap, attempts, ttl):
    p = pod(db, id)
    expires = min(now + args.minutes * 60, p["created"] + p["lifetime"] - 300)
    lease = str(uuid.uuid4())
    db.execute(
        "update runpod_pods set state='leased',idle_until=NULL,idle_ttl_minutes=? where id=?",
        (ttl, id),
    )
    db.execute(
        "insert into runpod_leases(pod_id,owner,state,expires_at,lease_id,holder) values(?,?,'active',?,?,?)",
        (id, user.token_id, expires, lease, args.holder),
    )
    result = {
        k: p[k]
        for k in ("id", "name", "pool", "mode", "gpu", "image", "disk_gb", "created")
    }
    result.update(
        pod_id=id,
        lease_id=lease,
        expires_at=expires,
        reused=reused,
        hourly_usd=p["rate"],
        watchdog_mode="houston",
        ssh=snap.get("ssh"),
        gpu_attempts=attempts,
    )
    if key:
        db.execute(
            "update operations set result=? where actor=? and key=?",
            (json.dumps(result), user.token_id, key),
        )
    return result

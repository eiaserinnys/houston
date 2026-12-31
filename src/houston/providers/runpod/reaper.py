from datetime import datetime

import httpx

from ...core.alerts import alert
from ...core.audit import record
from ...core.db import transaction
from ...core.destroy import DestroyBasis as B
from ...core.destroy import DestroyProof
from .ledger import active, pod, recover


def evaluate_deletion_basis(
    pod, lease, provider_snapshot, now, server_started_at, grace_sec
):
    if pod["state"] not in ("leased", "idle"):
        return
    snap = provider_snapshot or {}
    if {snap.get("desiredStatus"), snap.get("status")} & {
        "TERMINATED",
        "EXITED",
        "STOPPED",
        "DEAD",
        "FAILED",
    }:
        return B.TERMINAL
    stop = snap.get("stopAt")
    if isinstance(stop, str):
        stop = datetime.fromisoformat(stop).timestamp()
    if stop and now >= stop + 60:
        return B.STOP
    if now >= pod["created"] + pod["lifetime"]:
        return B.MAX
    if (
        not pod.get("ssh_observed_at")
        and pod.get("boot_deadline_epoch")
        and now >= pod["boot_deadline_epoch"]
    ):
        return B.BOOT
    if pod["state"] == "idle" and now >= pod["idle_until"]:
        return B.IDLE
    if lease and now >= max(lease["expires_at"], server_started_at) + grace_sec:
        return B.EXPIRED


async def destroy(pool, id, basis, actor, now):
    db = pool.db
    with transaction(db):
        p = pod(db, id)
        if p["state"] not in ("idle", "leased", "reaping", "rollback"):
            return
        if p["state"] == "reaping":
            basis = B(p["basis"])
        DestroyProof(id, basis, actor).authorize(db, "runpod")
        if basis == B.BOOT and p["state"] != "reaping":
            record(db, "boot_failed", actor, id)
        db.execute(
            "update runpod_leases set state=? where pod_id=? and state='active'",
            ("expired" if basis == B.EXPIRED else "ended", id),
        )
        db.execute(
            "update runpod_pods set state='reaping',basis=?,reaping_at=coalesce(reaping_at,?) where id=?",
            (basis, now, id),
        )
    try:
        await pool.api.delete_pod(id)
    except httpx.HTTPError:
        record(db, "delete", actor, id, basis, "failed")
        raise
    pool.remote.pop(id, None)
    pool.snapshots.pop(id, None)
    db.execute("update runpod_pods set state='deleted' where id=?", (id,))
    record(db, "delete", actor, id, basis)


async def sweep(pool, snaps, now, observe):
    db = pool.db
    if not observe:
        recover(pool, snaps, now)
    count = 0
    for row in db.execute(
        "select id from runpod_pods where state in ('leased','idle','reaping','rollback') order by reaping_at"
    ).fetchall():
        id = row[0]
        snap = snaps.get(id)
        if snap is None:
            try:
                snap = await pool.api.get(id)
            except httpx.HTTPError:
                continue
            if snap is None:
                if not observe:
                    with transaction(db):
                        db.execute(
                            "update runpod_pods set state='terminated_externally' where id=? and state!='deleted'",
                            (id,),
                        )
                        db.execute(
                            "update runpod_leases set state='ended' where pod_id=? and state='active'",
                            (id,),
                        )
                        record(db, "external", "scheduler", id, "404")
                continue
        p = pod(db, id)
        if p["state"] == "reaping" and now - p["reaping_at"] >= 600:
            alert(db, "stuck:" + id, 1, now, pool.url)
        if observe or count >= 3:
            continue
        basis = (
            B(p["basis"])
            if p["state"] == "reaping"
            else B.ROLLBACK
            if p["state"] == "rollback"
            else evaluate_deletion_basis(
                p, active(db, id), snap, now, pool.started, pool.cfg.grace_sec
            )
        )
        if basis:
            count += 1
            try:
                await destroy(pool, id, basis, "scheduler", now)
            except httpx.HTTPError:
                continue
    n = db.execute(
        "select count(*) from audit_events where action='delete' and outcome='ok' and reason in ('lease_expired','boot_deadline','max_lifetime') and at>=?",
        (now - 600,),
    ).fetchone()[0]
    if n > 5:
        alert(db, "expiry", 1, now, pool.url)

import time
import uuid
from datetime import UTC, datetime

import httpx
from fastapi import HTTPException

from ...core.audit import record
from ...core.db import transaction
from ...core.destroy import DestroyBasis as B
from ...core.guardrails import check
from .billing import Billing, rate
from .ledger import active, assign, pod, replay
from .reaper import destroy, evaluate_deletion_basis, sweep


class Pool:
    name = "runpod"

    def __init__(self, db, api, config):
        self.db = db
        self.api = api
        self.cfg = config.runpod
        self.url = config.alerts.webhook
        self.started = time.time()
        self.remote = {}
        self.snapshots = {}
        self.billing = Billing(self)

    def register_routes(self, app):
        from .routes import register

        register(app, self)

    def spend_snapshot(self):
        return self.billing.snapshot

    async def reconcile_tick(self, observe_only):
        await self.tick(time.time(), observe_only)

    async def tick(self, now, observe):
        pods = await self.api.list()
        self.snapshots = {p["id"]: p for p in pods}
        self.remote = {p["id"]: rate(p, self.cfg) for p in pods}
        await sweep(self, self.snapshots, now, observe)
        await self.billing.refresh(now, pods)

    def inventory(self):
        managed = {
            r["id"]: dict(r)
            for r in self.db.execute(
                "select * from runpod_pods where state not in ('deleted','terminated_externally')"
            )
        }
        return list(managed.values()) + [
            {"id": id, "state": "unmanaged", "rate": v}
            for id, v in self.remote.items()
            if id not in managed
        ]

    async def acquire(self, user, args, key, once):
        db, c = self.db, self.cfg
        now = time.time()
        payload = str(once) + args.model_dump_json()
        if prior := replay(db, user, key, payload):
            return prior
        if not once:
            with transaction(db):
                for row in db.execute(
                    "select * from runpod_pods where state='idle' and mode='pool' and pool=? and created+lifetime>? order by idle_until",
                    (args.pool, now + 300),
                ):
                    id = row["id"]
                    if id in self.remote and not evaluate_deletion_basis(
                        dict(row),
                        None,
                        self.snapshots.get(id),
                        now,
                        self.started,
                        c.grace_sec,
                    ):
                        if key:
                            db.execute(
                                "insert into operations values(?,?,?,NULL)",
                                (user.token_id, key, payload),
                            )
                        return assign(db, id, user, now, args.minutes, True, key)
        if self.billing.cached is None:
            rows = await self.api.list()
            self.remote.update({p["id"]: rate(p, c) for p in rows})
            self.snapshots.update({p["id"]: p for p in rows})
        await self.billing.refresh(now, self.snapshots.values())
        name = f"hou-{args.pool}-{int(now)}-{uuid.uuid4().hex[:10]}"
        with transaction(db):
            if prior := replay(db, user, key, payload):
                return prior
            check(self, now, args.pool)
            if key:
                db.execute(
                    "insert into operations values(?,?,?,NULL)",
                    (user.token_id, key, payload),
                )
            db.execute("insert into runpod_slot_reservations values(?,?)", (name, now))
            record(db, "create", user.name, name, "cold", "intent")
        try:
            created = await self.api.create(
                c.template
                | {
                    "name": name,
                    "stopAt": datetime.fromtimestamp(now + c.lifetime, UTC).isoformat(),
                }
            )
        except httpx.HTTPError as error:
            record(db, "boot_failed", user.name, name, "provider", "failed")
            if (
                isinstance(error, httpx.HTTPStatusError)
                and 400 <= error.response.status_code < 500
            ):
                with transaction(db):
                    db.execute(
                        "delete from runpod_slot_reservations where name=?", (name,)
                    )
                    db.execute(
                        "delete from operations where actor=? and key=?",
                        (user.token_id, key),
                    )
            raise
        id = created["id"]
        price = rate(created, c)
        self.remote[id] = price
        self.snapshots[id] = created
        with transaction(db):
            db.execute("delete from runpod_slot_reservations where name=?", (name,))
            db.execute(
                "insert into runpod_pods values(?,?,'rollback',?,?,?,?,?,NULL,NULL,?,NULL,NULL)",
                (
                    id,
                    name,
                    "oneshot" if once else "pool",
                    args.pool,
                    now,
                    c.lifetime,
                    now + c.boot_seconds,
                    price,
                ),
            )
            record(db, "create", user.name, id, "cold")
            if price <= c.hourly_limit and sum(self.remote.values()) <= c.burn_limit:
                return assign(db, id, user, now, args.minutes, False, key)
            db.execute(
                "delete from operations where actor=? and key=?", (user.token_id, key)
            )
        await destroy(self, id, B.ROLLBACK, user.name, time.time())
        raise HTTPException(429, "budget")

    async def mutate(self, op, user, args):
        db, c, id = self.db, self.cfg, args.pod_id
        now = time.time()
        p = pod(db, id)
        lease = active(db, id)
        admin = user.role == "admin"
        shared = p["pool"] == "default" and p["mode"] == "pool"
        if op == "delete" and shared and not admin:
            raise HTTPException(403, "shared_pool_protected")
        if not admin and (not lease or lease["owner"] != user.token_id):
            raise HTTPException(403, "forbidden")
        if op == "delete":
            if p["state"] not in ("idle", "leased"):
                raise HTTPException(409, "inactive")
            await destroy(self, id, B.FORCE if admin else B.OWNER, user.name, now)
            return {"deleted": True}
        if not lease or now >= max(lease["expires_at"], self.started) + c.grace_sec:
            raise HTTPException(409, "expired")
        if op == "ssh-ready":
            if p["ssh_observed_at"] is None:
                db.execute(
                    "update runpod_pods set ssh_observed_at=?,boot_deadline_epoch=NULL where id=?",
                    (now, id),
                )
                record(db, "boot_ready", user.name, id)
            return pod(db, id)
        if op == "renew":
            expiry = min(now + args.minutes * 60, p["created"] + p["lifetime"] - 300)
            if expiry <= now:
                raise HTTPException(409, "lifetime")
            db.execute(
                "update runpod_leases set expires_at=? where id=?",
                (expiry, lease["id"]),
            )
            return {"expires_at": expiry}
        blocked = args.terminate and shared and not admin
        if p["mode"] == "oneshot" or (args.terminate and not blocked):
            await destroy(self, id, B.OWNER, user.name, now)
            return {"deleted": True}
        with transaction(db):
            db.execute(
                "update runpod_leases set state='released' where id=?", (lease["id"],)
            )
            db.execute(
                "update runpod_pods set state='idle',idle_until=? where id=?",
                (now + c.idle_ttl_minutes * 60, id),
            )
        return {"state": "idle", "terminate_blocked": blocked}

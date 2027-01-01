import time
import uuid
from datetime import UTC, datetime

import httpx
from fastapi import HTTPException

from ...core.audit import record
from ...core.db import transaction
from ...core.destroy import DestroyBasis as B
from ...core.guardrails import (
    HEDGE_RATE_WINDOWS,
    RATE_WINDOWS,
    capacity,
    check,
    check_rate,
)
from .billing import Billing, rate
from .launch import Launch, classify, log_provider_error, rejected
from .ledger import active, assign, forget, pod, replay
from .reaper import destroy, evaluate_deletion_basis, sweep


def idle_expiry(config, row, args, now, floor_minutes):
    if row["quarantined_at"] is not None:
        return now
    ttl = args.idle_ttl_minutes or row["idle_ttl_minutes"] or config.idle_ttl_minutes
    return now + max(ttl, floor_minutes) * 60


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
            r["id"]: dict(r, quarantined=r["quarantined_at"] is not None)
            for r in self.db.execute(
                "select p.*,l.holder,l.lease_id,l.expires_at from runpod_pods p left join runpod_leases l on p.id=l.pod_id and l.state='active' where p.state not in ('deleted','terminated_externally')"
            )
        }
        return list(managed.values()) + [
            {
                "id": id,
                "state": "unmanaged",
                "gpu": None,
                "requested_gpu": None,
                "actual_gpu": (self.snapshots[id].get("gpu") or {}).get("id"),
                "quarantined": False,
                "quarantine_reason": None,
                "image": None,
                "holder": None,
                "lease_id": None,
                "expires_at": None,
                "idle_until": None,
                "rate": v,
            }
            for id, v in self.remote.items()
            if id not in managed
        ]

    async def acquire(self, user, args, key, once):
        db, c = self.db, self.cfg
        now = time.time()
        spec = Launch(c, args)
        if args.dry_run:
            return {
                "dry_run": True,
                "gpu_candidates": spec.candidates,
                "hourly_usd": c.hourly + c.disk_hourly,
            }
        payload = str(once) + args.model_dump_json()
        if prior := replay(db, user, key, payload):
            return prior
        if not once:
            with transaction(db):
                rows = db.execute(
                    "select * from runpod_pods where state='idle' and quarantined_at is null and mode='pool' and pool=? and created+lifetime>? order by idle_until",
                    (args.pool, now + args.minutes * 60 + 300),
                )
                rank = {gpu: i for i, gpu in enumerate(spec.candidates)}
                for row in sorted(rows, key=lambda r: rank.get(r["gpu"], len(rank))):
                    id = row["id"]
                    if id in args.exclude_pods:
                        continue
                    if (
                        id in self.remote
                        and spec.matches(row, self.snapshots[id])
                        and not evaluate_deletion_basis(
                            dict(row),
                            None,
                            self.snapshots.get(id),
                            now,
                            self.started,
                            c.grace_sec,
                        )
                    ):
                        if key:
                            db.execute(
                                "insert into operations(actor,key,payload,created_at) values(?,?,?,?)",
                                (user.token_id, key, payload, now),
                            )
                        return assign(
                            db,
                            id,
                            user,
                            now,
                            args,
                            True,
                            key,
                            self.snapshots[id],
                            [],
                            spec,
                        )
        if self.billing.cached is None:
            rows = await self.api.list()
            self.remote.update({p["id"]: rate(p, c) for p in rows})
            self.snapshots.update({p["id"]: p for p in rows})
        await self.billing.refresh(now, self.snapshots.values())
        attempts = []
        candidates = spec.candidates or [None]
        for index, gpu in enumerate(candidates):
            now = time.time()
            name = f"hou-{args.pool}-{int(now)}-{uuid.uuid4().hex[:12]}"
            with transaction(db):
                if prior := replay(db, user, key, payload):
                    return prior
                evict = check(self, now, args.pool, args.hedge)
                if index == 0:
                    check_rate(
                        db, now, HEDGE_RATE_WINDOWS if args.hedge else RATE_WINDOWS
                    )
                    record(db, "create", user.name, name, "cold", "intent")
                if key:
                    db.execute(
                        "insert into operations(actor,key,payload,created_at,reservation_name) values(?,?,?,?,?)",
                        (user.token_id, key, payload, now, name),
                    )
                db.execute(
                    "insert into runpod_slot_reservations values(?,?)", (name, now)
                )
            if evict:
                # No await before destroy: it marks the pod reaping before its first await.
                try:
                    await destroy(self, evict, B.SLOT, user.name, now)
                except httpx.HTTPError:
                    with transaction(db):
                        record(db, "create", user.name, name, "account_limit", "failed")
                        forget(db, name)
                    capacity("account_limit")
            data = spec.template | {
                "name": name,
                "stopAt": datetime.fromtimestamp(now + spec.lifetime, UTC).isoformat(),
            }
            if gpu:
                data["gpu"] = {"count": 1} | data.get("gpu", {}) | {"id": gpu}
            try:
                created = await self.api.create(data)
                attempts.append({"gpu": gpu, "outcome": "ok"})
                break
            except httpx.HTTPError as error:
                kind, status = classify(error)
                if kind == "provider_error":
                    log_provider_error(error)
                attempts.append({"gpu": gpu, "outcome": kind})
                retry = kind == "gpu_unavailable" and index + 1 < len(candidates)
                with transaction(db):
                    record(db, "create", user.name, name, kind, "failed")
                    if (
                        isinstance(error, httpx.HTTPStatusError)
                        and 400 <= error.response.status_code < 500
                    ):
                        forget(db, name)
                    elif retry:
                        db.execute(
                            "delete from operations where reservation_name=? and result is null",
                            (name,),
                        )
                if not retry:
                    raise rejected(kind, status, attempts) from error
        id = created["id"]
        assigned = (created.get("gpu") or {}).get("id") or gpu
        price = rate(created, c)
        self.remote[id] = price
        self.snapshots[id] = created
        with transaction(db):
            db.execute(
                "insert into runpod_pods(id,name,state,mode,pool,created,lifetime,boot_deadline_epoch,rate,gpu,requested_gpu,actual_gpu,image,disk_gb,idle_ttl_minutes) values(?,?,'rollback',?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    id,
                    name,
                    "oneshot" if once else "pool",
                    args.pool,
                    now,
                    spec.lifetime,
                    now + c.boot_seconds,
                    price,
                    assigned,
                    spec.requested,
                    assigned,
                    spec.image,
                    spec.disk,
                    spec.ttl,
                ),
            )
            record(db, "create", user.name, id, "cold")
            if (
                spec.affordable(created, price)
                and sum(self.remote.values()) <= c.burn_limit
            ):
                result = assign(
                    db, id, user, now, args, False, key, created, attempts, spec
                )
                forget(db, name)
                return result
            forget(db, name)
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
        if args.lease_id and (not lease or args.lease_id != lease["lease_id"]):
            raise HTTPException(409, "lease_mismatch")
        if op == "delete":
            if p["state"] not in ("idle", "leased"):
                raise HTTPException(409, "inactive")
            await destroy(self, id, B.FORCE if admin else B.OWNER, user.name, now)
            return {"deleted": True}
        if not lease or now >= max(lease["expires_at"], self.started) + c.grace_sec:
            raise HTTPException(409, "expired")
        if op == "ssh-ready":
            with transaction(db):
                if p["ssh_observed_at"] is None:
                    db.execute(
                        "update runpod_pods set ssh_observed_at=?,boot_deadline_epoch=NULL where id=?",
                        (now, id),
                    )
                    record(db, "boot_ready", user.name, id)
                if args.actual_gpu:
                    db.execute(
                        "update runpod_pods set actual_gpu=? where id=?",
                        (args.actual_gpu, id),
                    )
                    db.execute(
                        "update runpod_leases set actual_gpu=? where id=?",
                        (args.actual_gpu, lease["id"]),
                    )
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
        release = {
            "lease_id": lease["lease_id"],
            "watchdog_mode": "houston",
            "idle_expires_at": None,
        }
        blocked = args.terminate and shared
        if p["mode"] == "oneshot" or (args.terminate and not blocked):
            await destroy(self, id, B.OWNER, user.name, now)
            return release | {"deleted": True}
        idle_until = idle_expiry(
            c, p, args, now, c.idle_ttl_minutes if shared and not admin else 0
        )
        with transaction(db):
            db.execute(
                "update runpod_leases set state='released' where id=?", (lease["id"],)
            )
            db.execute(
                "update runpod_pods set state='idle',idle_until=? where id=?",
                (idle_until, id),
            )
        return release | {
            "idle_expires_at": idle_until,
            "state": "idle",
            "terminate_blocked": blocked,
        }

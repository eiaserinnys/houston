import time

import httpx
from fastapi import Depends, Header, HTTPException
from pydantic import BaseModel, Field

from ...core.audit import record
from ...core.auth import admin, worker
from ...core.db import transaction
from ...core.destroy import DestroyBasis as B
from .ledger import active, pod
from .reaper import destroy, evaluate_deletion_basis


class Report(BaseModel, extra="forbid"):
    reason: str = Field(min_length=1)
    lease_id: str | None = None


class Ready(BaseModel, extra="forbid"):
    actual_gpu: str | None = None


class Input(Ready):
    pod_id: str = ""
    pool: str = Field(default="default", pattern="^[a-z0-9]{1,24}$")
    minutes: int = Field(default=30, gt=0)
    terminate: bool = False
    all: bool = False
    hedge: bool = False
    gpu: str | None = None
    gpu_fallbacks: list[str] = []
    exclude_pods: list[str] = []
    image: str | None = None
    disk_gb: int | None = Field(None, gt=0)
    hourly_usd: float | None = Field(None, gt=0)
    idle_ttl_minutes: int | None = Field(None, gt=0)
    max_lifetime_minutes: int | None = Field(None, gt=5)
    holder: str | None = None
    ssh_public_key: str | None = None
    dry_run: bool = False
    lease_id: str | None = None


def register(app, pool):
    prefix = "/v1/runpod/"

    @app.get(prefix + "balance")
    async def balance(user=Depends(worker)):
        return pool.spend_snapshot()

    @app.get(prefix + "estimate")
    async def estimate(minutes: int = 30, user=Depends(worker)):
        return {"cost": (pool.cfg.hourly + pool.cfg.disk_hourly) * minutes / 60}

    @app.get(prefix + "list")
    @app.get(prefix + "pool-status")
    @app.get(prefix + "verify-zero")
    async def inventory(user=Depends(worker)):
        return {
            "pods": pool.inventory(),
            "zero": not pool.inventory()
            and not pool.db.execute(
                "select 1 from runpod_slot_reservations"
            ).fetchone(),
        }

    @app.get(prefix + "status")
    async def status(pod_id: str, user=Depends(worker)):
        p = pod(pool.db, pod_id)
        lease = active(pool.db, pod_id)
        if user.role == "admin" or (lease and lease["owner"] == user.token_id):
            snap = await pool.api.get(pod_id)
            if snap:
                p["ssh"] = snap.get("ssh")
        return p

    @app.post(prefix + "cleanup")
    async def cleanup(args: Input, user=Depends(admin)):
        count = remaining = 0
        for item in pool.inventory():
            if item["state"] not in ("idle", "leased"):
                continue
            id = item["id"]
            if args.pod_id and args.pod_id != id:
                continue
            p = pod(pool.db, id)
            now = time.time()
            basis = (
                B.FORCE
                if args.all
                else evaluate_deletion_basis(
                    p,
                    active(pool.db, id),
                    pool.snapshots.get(id),
                    now,
                    pool.started,
                    pool.cfg.grace_sec,
                )
            )
            if not basis:
                continue
            if count >= 3:
                remaining += 1
            else:
                await destroy(pool, id, basis, user.name, now)
                count += 1
        return {"remaining": remaining}

    @app.post(prefix + "leases/{lease_id}/ssh-ready")
    async def ready(lease_id: str, args: Ready, user=Depends(worker)):
        row = pool.db.execute(
            "select pod_id from runpod_leases where lease_id=? and state='active'",
            (lease_id,),
        ).fetchone()
        if not row:
            raise HTTPException(404, "unknown_lease")
        return await change(
            "ssh-ready",
            Input(pod_id=row["pod_id"], lease_id=lease_id, actual_gpu=args.actual_gpu),
            user,
            None,
        )

    @app.post(prefix + "pods/{pod_id}/quarantine")
    @app.post(prefix + "pods/{pod_id}/report-unhealthy")
    async def quarantine(pod_id: str, args: Report, user=Depends(worker)):
        db = pool.db
        with transaction(db):
            p = pod(db, pod_id)
            if p["state"] not in ("idle", "leased"):
                raise HTTPException(409, "inactive")
            lease = active(db, pod_id)
            if (
                p["state"] == "leased"
                and user.role != "admin"
                and (not lease or lease["owner"] != user.token_id)
            ):
                raise HTTPException(403, "forbidden")
            if args.lease_id and (not lease or args.lease_id != lease["lease_id"]):
                raise HTTPException(409, "lease_mismatch")
            now = time.time()
            db.execute(
                "update runpod_pods set quarantined_at=?,quarantine_reason=?,quarantined_by=?,"
                "idle_until=case when state='idle' then ? else idle_until end where id=?",
                (now, args.reason, user.name, now, pod_id),
            )
            record(db, "quarantine", user.name, pod_id, args.reason)
        return pod(db, pod_id)

    @app.post(prefix + "{op}")
    async def change(
        op: str,
        args: Input,
        user=Depends(worker),
        idempotency_key: str | None = Header(None),
    ):
        try:
            if op in ("create", "acquire"):
                result = await pool.acquire(user, args, idempotency_key, op == "create")
            elif op in ("ssh-ready", "renew", "release", "delete"):
                result = await pool.mutate(op, user, args)
            else:
                raise HTTPException(404, "unknown_action")
        except (HTTPException, httpx.HTTPError) as e:
            record(
                pool.db,
                op,
                user.name,
                args.pod_id,
                str(e.detail) if isinstance(e, HTTPException) else "provider",
                "denied",
            )
            raise
        reason = "terminate_blocked" if result.get("terminate_blocked") else "requested"
        if args.hedge and op in ("create", "acquire"):
            reason = "requested_hedge"
        record(pool.db, op, user.name, result.get("pod_id", args.pod_id), reason)
        return result

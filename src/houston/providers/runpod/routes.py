import time

import httpx
from fastapi import Depends, Header, HTTPException
from pydantic import BaseModel, Field

from ...core.audit import record
from ...core.auth import admin, worker
from ...core.destroy import DestroyBasis as B
from .ledger import active, pod
from .reaper import destroy, evaluate_deletion_basis


class Input(BaseModel, extra="forbid"):
    pod_id: str = ""
    pool: str = Field(default="default", pattern="^[a-z0-9]{1,24}$")
    minutes: int = Field(default=30, gt=0)
    terminate: bool = False
    all: bool = False
    gpu: str | None = None
    gpu_fallbacks: list[str] = []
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
        record(
            pool.db,
            op,
            user.name,
            result.get("pod_id", args.pod_id),
            "terminate_blocked" if result.get("terminate_blocked") else "requested",
        )
        return result

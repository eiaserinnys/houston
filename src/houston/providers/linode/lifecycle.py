import asyncio
import json
import secrets
import sqlite3
import time

from fastapi import HTTPException
from pydantic import BaseModel, Field

from ...core.audit import record
from ...core.destroy import DestroyBasis
from .destroyer import check_delete_protection, destroy_node
from .drift import health_failures
from .guardrails import check_create
from .snapshot import snapshot_script
from .templates import render_node_bundle
from .transport import TransportError


class ProvisionRequest(BaseModel, extra="forbid"):
    label: str = Field(min_length=1)
    profile: str | None = None
    role: str | None = None
    lifecycle: str | None = None
    dry_run: bool = True
    rollback_on_failure: bool = True
    reason: str = "provision"


class ReplaceRequest(BaseModel, extra="forbid"):
    new_label: str | None = None
    dry_run: bool = True
    force_drain: bool = False
    rollback_on_failure: bool = True
    reason: str = "replace"


class DeleteRequest(BaseModel, extra="forbid"):
    reason: str = "requested"


class EnrollmentError(Exception):
    def __init__(self, stage, instance_id=None):
        self.stage = stage
        self.instance_id = instance_id
        super().__init__(stage)


def replay(db, user, key, payload):
    if not key:
        return None
    row = db.execute(
        "select * from operations where actor=? and key=?", (user.token_id, key)
    ).fetchone()
    if row:
        if row["payload"] != payload:
            raise HTTPException(409, "payload_mismatch")
        if not row["result"]:
            raise HTTPException(409, "in_progress")
        return json.loads(row["result"])
    return None


def begin_op(db, user, key, payload, now):
    if not key:
        return None
    try:
        db.execute(
            "insert into operations(actor,key,payload,created_at) values(?,?,?,?)",
            (user.token_id, key, payload, now),
        )
    except sqlite3.IntegrityError:
        prior = replay(db, user, key, payload)
        if prior is not None:
            return prior
        raise HTTPException(409, "in_progress")
    return None


def finish_op(db, user, key, result):
    if key:
        db.execute(
            "update operations set result=? where actor=? and key=?",
            (json.dumps(result), user.token_id, key),
        )


def drop_op(db, user, key):
    if key:
        db.execute(
            "delete from operations where actor=? and key=?", (user.token_id, key)
        )


def store_node(db, spec, instance_id, host, state, basis, now):
    db.execute(
        "insert into linode_nodes(label,profile,instance_id,host,role,lifecycle,protected,state,basis,spec_json,created_at,updated_at)"
        " values(?,?,?,?,?,?,?,?,?,?,?,?)"
        " on conflict(label) do update set profile=excluded.profile,"
        "instance_id=excluded.instance_id,host=excluded.host,role=excluded.role,"
        "lifecycle=excluded.lifecycle,protected=excluded.protected,state=excluded.state,"
        "basis=excluded.basis,spec_json=excluded.spec_json,updated_at=excluded.updated_at",
        (
            spec.label,
            spec.profile,
            instance_id,
            host,
            spec.role,
            spec.lifecycle,
            int(spec.protected),
            state,
            basis,
            spec.model_dump_json(),
            now,
            now,
        ),
    )


def active_row(db, label):
    return db.execute(
        "select * from linode_nodes where label=? and state != 'deleted'", (label,)
    ).fetchone()


async def _wait_instance(provider, created):
    instance = created
    if instance.get("status") == "running" and instance.get("ipv4"):
        return instance
    deadline = time.monotonic() + provider.instance_timeout
    while time.monotonic() < deadline:
        await asyncio.sleep(provider.poll_interval)
        instance = await provider.api.get_instance(created["id"])
        if instance and instance.get("status") == "running" and instance.get("ipv4"):
            return instance
    raise EnrollmentError("running", created["id"])


async def _wait_ssh(provider, target):
    deadline = time.monotonic() + provider.ssh_timeout
    while True:
        try:
            await provider.transport.run(target, "true\n")
            return
        except TransportError as error:
            if time.monotonic() >= deadline:
                raise EnrollmentError("ssh_wait", target.instance_id) from error
            await asyncio.sleep(provider.poll_interval)


async def _verify_health(provider, spec, target):
    health = spec.healthchecks
    route_checks = list(
        dict.fromkeys(
            list(health.routes_v6_unreachable)
            + list(spec.os.ipv6_unreachable_prefixes)
        )
    )
    if not (
        health.systemd_active
        or health.http_local
        or health.tcp_local
        or route_checks
    ):
        return
    raw = await provider.transport.run(target, snapshot_script(spec))
    try:
        snapshot = json.loads(raw)
    except (ValueError, TypeError):
        snapshot = {}
    healthy_live = {
        "status": "running",
        "region": spec.instance.region,
        "type": spec.instance.type,
        "tags": list(spec.tags),
        "backups_enabled": spec.instance.backups_enabled,
    }
    failures = health_failures(spec, healthy_live, snapshot)
    routes = set(snapshot.get("ipv6_unreachable_routes") or [])
    for prefix in route_checks:
        if prefix not in routes:
            failures.append(
                {
                    "field": f"health:route_v6_unreachable:{prefix}",
                    "expected": True,
                    "actual": False,
                    "severity": "restart_required",
                }
            )
    if failures:
        raise EnrollmentError("health", target.instance_id)


def _root_password():
    return secrets.token_urlsafe(24) + "Aa1!"


async def _create_instance(provider, spec, user, reason, now):
    db = provider.db
    record(db, "create", user.name, spec.label, reason, "intent", "linode")
    payload = {
        "label": spec.label,
        "region": spec.instance.region,
        "type": spec.instance.type,
        "image": spec.instance.image,
        "tags": list(spec.tags),
        "backups_enabled": spec.instance.backups_enabled,
    }
    if spec.instance.image:
        payload["root_pass"] = _root_password()
    if spec.instance.authorized_keys:
        payload["authorized_keys"] = list(spec.instance.authorized_keys)
    try:
        created = await provider.api.create_instance(payload)
    except Exception:
        record(db, "create", user.name, spec.label, "create", "failed", "linode")
        raise
    instance_id = created["id"]
    try:
        instance = await _wait_instance(provider, created)
        ipv4 = instance.get("ipv4") or []
        host = ipv4[0] if ipv4 else None
        if not host:
            raise EnrollmentError("running", instance_id)
        target = spec.model_copy(update={"instance_id": instance_id, "host": host})
        await _wait_ssh(provider, target)
        bundle = render_node_bundle(spec)
        await provider.transport.run(target, bundle["bootstrap_script"])
        await _verify_health(provider, spec, target)
    except EnrollmentError as error:
        if error.instance_id is None:
            error.instance_id = instance_id
        record(db, "create", user.name, spec.label, error.stage, "failed", "linode")
        raise
    except TransportError as error:
        record(db, "create", user.name, spec.label, "bootstrap", "failed", "linode")
        raise EnrollmentError("bootstrap", instance_id) from error
    except Exception as error:
        record(db, "create", user.name, spec.label, "unknown", "failed", "linode")
        raise EnrollmentError("unknown", instance_id) from error
    return instance_id, host


async def _create_with_rollback(
    provider, spec, user, reason, rollback_on_failure, now, key
):
    try:
        return await _create_instance(provider, spec, user, reason, now)
    except EnrollmentError as error:
        rolled_back = False
        if rollback_on_failure and error.instance_id is not None:
            await destroy_node(
                provider,
                spec,
                {"id": error.instance_id, "tags": list(spec.tags)},
                DestroyBasis.ROLLBACK,
                user.name,
                now,
                enforce_protection=False,
            )
            rolled_back = True
            drop_op(provider.db, user, key)
        raise HTTPException(
            502,
            {
                "detail": "provision_failed",
                "stage": error.stage,
                "rolled_back": rolled_back,
            },
        )


async def provision_node(provider, user, args, key, now):
    db = provider.db
    payload = args.model_dump_json()
    if prior := replay(db, user, key, payload):
        return prior
    try:
        spec = provider.target_spec(
            args.label, args.profile, args.role, args.lifecycle
        )
    except KeyError as error:
        missing = error.args[0] if error.args else None
        if args.profile and missing == args.profile:
            raise HTTPException(404, "unknown_profile")
        raise HTTPException(404, "unknown_node")
    if active_row(db, spec.label):
        raise HTTPException(409, "stored_node")
    summary = await check_create(provider, spec, now, actor=user.name)
    if args.dry_run:
        return {
            "dry_run": True,
            "label": spec.label,
            "profile": spec.profile,
            "role": spec.role,
            "lifecycle": spec.lifecycle,
            "protected": spec.protected,
            "tags": list(spec.tags),
            "hourly_usd": summary["hourly_usd"],
            "guardrails": summary,
            "reason": args.reason,
        }
    if prior := begin_op(db, user, key, payload, now):
        return prior
    instance_id, host = await _create_with_rollback(
        provider, spec, user, args.reason, args.rollback_on_failure, now, key
    )
    store_node(db, spec, instance_id, host, "active", None, now)
    record(db, "create", user.name, spec.label, args.reason, "ok", "linode")
    result = {
        "provisioned": True,
        "label": spec.label,
        "profile": spec.profile,
        "role": spec.role,
        "lifecycle": spec.lifecycle,
        "protected": spec.protected,
        "tags": list(spec.tags),
        "instance_id": instance_id,
        "host": host,
        "hourly_usd": summary["hourly_usd"],
        "reason": args.reason,
    }
    finish_op(db, user, key, result)
    return result


async def replace_node(provider, user, label, args, key, now):
    db = provider.db
    payload = args.model_dump_json()
    if prior := replay(db, user, key, payload):
        return prior
    old_spec = provider.resolve_node(label)
    old_live = await provider.find_instance(old_spec)
    if old_live is None:
        raise HTTPException(404, "unknown_instance")
    check_delete_protection(provider, old_spec, old_live, actor=user.name)
    new_label = args.new_label or f"{label}-r{int(now)}"
    if new_label == label or active_row(db, new_label):
        raise HTTPException(409, "stored_node")
    try:
        new_spec = provider.target_spec(
            new_label, old_spec.profile, old_spec.role, old_spec.lifecycle
        )
    except KeyError as error:
        raise HTTPException(404, "unknown_profile") from error
    summary = await check_create(provider, new_spec, now, actor=user.name)
    if args.dry_run:
        return {
            "dry_run": True,
            "label": label,
            "new_label": new_label,
            "old_instance_id": old_live.get("id"),
            "guardrails": summary,
            "reason": args.reason,
        }
    if prior := begin_op(db, user, key, payload, now):
        return prior
    instance_id, host = await _create_with_rollback(
        provider, new_spec, user, args.reason, args.rollback_on_failure, now, key
    )
    store_node(db, new_spec, instance_id, host, "active", None, now)
    record(db, "create", user.name, new_label, args.reason, "ok", "linode")
    old_host = old_live.get("host") or (old_live.get("ipv4") or [None])[0]
    old_target = old_spec.model_copy(
        update={"instance_id": old_live.get("id"), "host": old_host}
    )
    active = True
    try:
        raw = await provider.transport.run(old_target, snapshot_script(old_spec))
        snapshot = json.loads(raw)
        active = bool(snapshot.get("active_workload_detected", False))
    except (TransportError, ValueError, TypeError):
        active = True
    if active and not args.force_drain:
        result = {
            "replaced": False,
            "status": "drain_pending",
            "label": label,
            "new_label": new_label,
            "old_instance_id": old_live.get("id"),
            "new_instance_id": instance_id,
            "active_workload_detected": True,
            "force_drain": False,
        }
        record(db, "replace", user.name, label, "drain_pending", "drain_pending", "linode")
        finish_op(db, user, key, result)
        return result
    try:
        await provider.transport.run(
            old_target, "systemctl stop haniel.service 2>/dev/null || true\n"
        )
    except TransportError:
        record(db, "replace", user.name, label, "offboard_failed", "failed", "linode")
    await destroy_node(
        provider, old_spec, old_live, DestroyBasis.REPLACED, user.name, now
    )
    record(db, "replace", user.name, label, args.reason, "ok", "linode")
    result = {
        "replaced": True,
        "status": "replaced",
        "label": label,
        "new_label": new_label,
        "old_instance_id": old_live.get("id"),
        "new_instance_id": instance_id,
        "host": host,
        "active_workload_detected": active,
        "force_drain": args.force_drain,
    }
    finish_op(db, user, key, result)
    return result


async def delete_node(provider, user, label, args, now):
    spec = provider.resolve_node(label)
    live = await provider.find_instance(spec)
    if live is None:
        raise HTTPException(404, "unknown_instance")
    check_delete_protection(provider, spec, live, actor=user.name)
    await destroy_node(
        provider, spec, live, DestroyBasis.FORCE, user.name, now
    )
    return {"deleted": True, "label": label}

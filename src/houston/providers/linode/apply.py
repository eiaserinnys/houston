import json
import shlex

from pydantic import BaseModel, Field

from ...core.audit import record
from .drift import (
    REPLACE,
    RESTART,
    SAFE,
    collect_node_drift,
    health_failures,
)
from .snapshot import snapshot_script
from .templates import _heredoc, _ipv4_prefer_unit, _unit_name, render_node_bundle

UNIT_FIELDS = {
    "oom_score_adjust",
    "child_scope_slice",
    "worker_child_oom_score_adj",
    "session_isolation_mode",
    "protected_processes",
}


class ApplyRequest(BaseModel, extra="forbid"):
    node: str | None = None
    dry_run: bool = True
    reason: str = Field(min_length=1)
    allow_restart: bool = False
    force: bool = False
    fail_fast: bool = True


def _is_unit_field(field):
    return field.startswith(("unit:", "child_slice:")) or field in UNIT_FIELDS


def render_apply_script(spec, fields):
    bundle = render_node_bundle(spec)
    q = shlex.quote
    parts = ["#!/usr/bin/env bash", "set -euo pipefail", ""]
    if "tmpfiles" in fields:
        tmpfile = spec.os.resolved_tmpfiles_path
        parts.append(_heredoc(tmpfile, bundle["tmpfiles_conf"], "HOUSTON_TMPFILES"))
        parts.append(f"systemd-tmpfiles --create {q(tmpfile)}")
        parts.append("")
    ufw_fields = [f for f in fields if f == "ufw_active" or f.startswith("ufw:")]
    if ufw_fields:
        for port in spec.os.ufw_allowed_ports:
            parts.append(f"ufw allow {q(port)}")
        if "ufw_active" in fields:
            parts.append("ufw --force enable")
        parts.append("")
    cron_fields = {f.split(":", 1)[1] for f in fields if f.startswith("crontab:")}
    if cron_fields:
        crons = [c for c in spec.services.crontabs if c.marker in cron_fields]
        parts += [
            "apply_crontab() {",
            '  local user="$1" marker="$2" line="$3"',
            "  local tmp",
            "  tmp=$(mktemp)",
            '  crontab -u "$user" -l 2>/dev/null >"$tmp" || true',
            '  grep -Fq "$marker" "$tmp" || echo "$line" >>"$tmp"',
            '  crontab -u "$user" "$tmp"',
            '  rm -f "$tmp"',
            "}",
        ]
        for cron in crons:
            parts.append(
                f"apply_crontab '{cron.user}' '{cron.marker}' {q(cron.line)}"
            )
        parts.append("")
    ipv4_fields = [
        f
        for f in fields
        if f.startswith(("ipv6_unreachable_route:", "ipv4_prefer_unit:"))
    ]
    if ipv4_fields:
        prefer = _ipv4_prefer_unit(spec)
        if prefer is not None:
            parts.append(
                _heredoc(
                    f"/etc/systemd/system/{spec.os.ipv4_prefer_unit}",
                    prefer,
                    "HOUSTON_IPV4",
                )
            )
            parts.append("systemctl daemon-reload")
            parts.append(f"systemctl enable --now {q(spec.os.ipv4_prefer_unit)}")
        for prefix in spec.os.ipv6_unreachable_prefixes:
            parts.append(f"/usr/sbin/ip -6 route replace unreachable {q(prefix)}")
        parts.append("")
    if "tmp_mount_masked" in fields and spec.os.mask_tmp_mount:
        parts += ["systemctl mask tmp.mount", ""]
    if "swap_gb" in fields and spec.os.swap_gb > 0:
        mb = int(spec.os.swap_gb * 1024)
        parts += [
            "if ! swapon --show | grep -q '/swapfile'; then",
            f"  fallocate -l {spec.os.swap_gb}G /swapfile || dd if=/dev/zero of=/swapfile bs=1M count={mb}",
            "  chmod 600 /swapfile",
            "  mkswap /swapfile",
            "  swapon /swapfile",
            "  grep -Fq '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab",
            "fi",
            "",
        ]
    drop_fields = {f.split(":", 1)[1] for f in fields if f.startswith("drop_in:")}
    for name in sorted(drop_fields):
        content = bundle["drop_ins"].get(name)
        if content is not None:
            service = _unit_name(spec.systemd.service_name)
            parts.append(
                _heredoc(
                    f"/etc/systemd/system/{service}.d/{name}",
                    content,
                    "HOUSTON_DROPIN",
                )
            )
    if drop_fields and not any(_is_unit_field(f) for f in fields):
        parts += ["systemctl daemon-reload", ""]
    unit_fields = [f for f in fields if _is_unit_field(f)]
    if unit_fields:
        service = _unit_name(spec.systemd.service_name)
        parts.append(
            _heredoc(f"/etc/systemd/system/{service}", bundle["systemd_unit"], "HOUSTON_UNIT")
        )
        for name, content in bundle["drop_ins"].items():
            parts.append(
                _heredoc(
                    f"/etc/systemd/system/{service}.d/{name}",
                    content,
                    "HOUSTON_DROPIN",
                )
            )
        if bundle["child_slice_unit"] is not None:
            parts.append(
                _heredoc(
                    f"/etc/systemd/system/{spec.systemd.isolation.child_scope_slice}",
                    bundle["child_slice_unit"],
                    "HOUSTON_SLICE",
                )
            )
        parts += [
            "systemctl daemon-reload",
            f"systemctl restart {q(service)}",
            "",
        ]
    for field in fields:
        if field.startswith("health:systemd_active:"):
            unit = field.split(":", 2)[2]
            parts.append(f"systemctl restart {q(unit)}")
        elif field.startswith("runner_service:"):
            unit = field.split(":", 1)[1]
            parts.append(f"systemctl restart {q(unit)}")
        elif field.startswith(("health:http:", "health:tcp:")):
            service = _unit_name(spec.systemd.service_name)
            parts.append(f"systemctl restart {q(service)}")
    if parts and parts[-1] != "":
        parts.append("")
    return "\n".join(parts)


def _classify(drifts):
    safe = [d["field"] for d in drifts if d["severity"] == SAFE]
    restart = [d["field"] for d in drifts if d["severity"] == RESTART]
    replace = [d["field"] for d in drifts if d["severity"] == REPLACE]
    return safe, restart, replace


async def _apply_one(provider, spec, args, user, now):
    db = provider.db
    if not spec.ssh_enabled:
        collected = await collect_node_drift(provider, spec, skip_ssh=True)
        drifts = collected["drifts"]
        node = {
            "label": spec.label,
            "status": "skipped_ssh_disabled",
            "drifts": drifts,
            "planned": [],
            "applied": [],
            "skipped": [
                {
                    "field": drift["field"],
                    "severity": drift["severity"],
                    "reason": "ssh_disabled",
                }
                for drift in drifts
            ],
            "active_workload_detected": False,
            "health_failures": [],
        }
        record(
            db,
            "apply",
            user.name,
            spec.label,
            args.reason,
            "skipped_ssh_disabled",
            "linode",
        )
        return node, False
    live = await provider.find_instance(spec)
    collected = await collect_node_drift(provider, spec)
    drifts = collected["drifts"]
    active = bool(collected["active_workload_detected"])
    safe, restart, replace = _classify(drifts)
    restart_allowed = args.allow_restart and (args.force or not active)
    applied = list(safe) + (list(restart) if restart_allowed else [])
    skipped = []
    if not restart_allowed:
        reason = "skipped_busy" if active else "restart_not_allowed"
        skipped += [
            {"field": f, "severity": RESTART, "reason": reason} for f in restart
        ]
    skipped += [
        {"field": f, "severity": REPLACE, "reason": "replace_required"} for f in replace
    ]
    node = {
        "label": spec.label,
        "status": "planned" if args.dry_run else "applied",
        "drifts": drifts,
        "planned": applied if args.dry_run else [],
        "applied": [],
        "skipped": skipped,
        "active_workload_detected": active,
        "health_failures": [],
    }
    if args.dry_run:
        record(db, "apply", user.name, spec.label, args.reason, "dry_run", "linode")
        return node, False
    if not drifts:
        node["status"] = "clean"
        record(db, "apply", user.name, spec.label, args.reason, "ok", "linode")
        return node, False
    if applied:
        script = render_apply_script(spec, applied)
        target = spec.model_copy(
            update={
                "host": spec.host
                or ((live or {}).get("ipv4") or [None])[0],
                "instance_id": (live or {}).get("id") or spec.instance_id,
            }
        )
        await provider.transport.run(target, script)
        node["applied"] = applied
        raw = await provider.transport.run(target, snapshot_script(spec))
        try:
            snapshot_after = json.loads(raw)
        except (ValueError, TypeError):
            snapshot_after = {}
        failures = [d["field"] for d in health_failures(spec, live, snapshot_after)]
        if failures:
            node["status"] = "failed"
            node["health_failures"] = failures
            record(db, "apply", user.name, spec.label, args.reason, "failed", "linode")
            return node, True
    busy = any(s["reason"] == "skipped_busy" for s in skipped)
    if busy and not applied:
        node["status"] = "skipped_busy"
        record(db, "apply", user.name, spec.label, args.reason, "skipped_busy", "linode")
        return node, False
    node["status"] = "applied"
    record(db, "apply", user.name, spec.label, args.reason, "ok", "linode")
    return node, False


async def apply_drift(provider, args, user, now):
    if args.node:
        specs = [provider.resolve_node(args.node)]
    else:
        specs = provider.inventory_specs()
    results = []
    stopped = False
    for index, spec in enumerate(specs):
        node, failed = await _apply_one(provider, spec, args, user, now)
        results.append(node)
        if failed and args.fail_fast:
            stopped = True
            remaining = [s.label for s in specs[index + 1 :]]
            break
    else:
        remaining = []
    return {
        "dry_run": args.dry_run,
        "stopped_early": stopped,
        "remaining": remaining,
        "nodes": results,
    }

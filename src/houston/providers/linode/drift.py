import json
from decimal import Decimal, InvalidOperation

from .snapshot import snapshot_script
from .templates import render_node_bundle
from .transport import TransportError

SAFE = "safe_online"
RESTART = "restart_required"
REPLACE = "replace_required"

_MEMORY_UNITS = {"K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}


def memory_bytes(value):
    if value is None:
        return None
    text = str(value).strip()
    if text in ("", "infinity"):
        return text
    unit = text[-1].upper()
    if unit in _MEMORY_UNITS:
        number, multiplier = text[:-1], _MEMORY_UNITS[unit]
    elif unit == "B":
        number, multiplier = text[:-1], 1
    else:
        number, multiplier = text, 1
    try:
        return Decimal(number) * multiplier
    except InvalidOperation:
        return text


def _memory_equal(expected, actual):
    return memory_bytes(expected) == memory_bytes(actual)


def _drift(field, expected, actual, severity):
    return {
        "field": field,
        "expected": expected,
        "actual": actual,
        "severity": severity,
    }


def _version_ok(expected, actual):
    if not actual:
        return False
    return actual == expected or actual.startswith(expected + ".")


def _api_drift(spec, live):
    if live is None:
        return [_drift("exists", True, False, REPLACE)]
    if live.get("status") != "running":
        return [_drift("status", "running", live.get("status"), RESTART)]
    drifts = []
    if live.get("region") != spec.instance.region:
        drifts.append(_drift("region", spec.instance.region, live.get("region"), REPLACE))
    if live.get("type") != spec.instance.type:
        drifts.append(_drift("type", spec.instance.type, live.get("type"), REPLACE))
    if sorted(live.get("tags") or []) != sorted(spec.tags):
        drifts.append(
            _drift("tags", sorted(spec.tags), sorted(live.get("tags") or []), REPLACE)
        )
    if bool(live.get("backups_enabled")) != spec.instance.backups_enabled:
        drifts.append(
            _drift(
                "backups_enabled",
                spec.instance.backups_enabled,
                bool(live.get("backups_enabled")),
                REPLACE,
            )
        )
    return drifts


def _safe_drift(spec, bundle, snapshot, drifts):
    if snapshot.get("tmpfiles", "").strip() != bundle["tmpfiles_conf"].strip():
        drifts.append(_drift("tmpfiles", True, False, SAFE))
    crontabs = snapshot.get("crontabs") or {}
    for cron in spec.services.crontabs:
        key = f"{cron.user}:{cron.marker}"
        if not crontabs.get(key, False):
            drifts.append(_drift(f"crontab:{cron.marker}", True, False, SAFE))
    ufw = snapshot.get("ufw") or {}
    if not ufw.get("active"):
        drifts.append(_drift("ufw_active", True, False, SAFE))
    allowed = set(ufw.get("allowed") or [])
    for port in spec.os.ufw_allowed_ports:
        if port not in allowed:
            drifts.append(_drift(f"ufw:{port}", True, False, SAFE))
    routes = set(snapshot.get("ipv6_unreachable_routes") or [])
    for prefix in spec.os.ipv6_unreachable_prefixes:
        if prefix not in routes:
            drifts.append(_drift(f"ipv6_unreachable_route:{prefix}", True, False, SAFE))
    if bool(snapshot.get("tmp_mount_masked")) != bool(spec.os.mask_tmp_mount):
        drifts.append(
            _drift(
                "tmp_mount_masked",
                bool(spec.os.mask_tmp_mount),
                bool(snapshot.get("tmp_mount_masked")),
                SAFE,
            )
        )
    actual_swap = float(snapshot.get("swap_gb") or 0)
    expected_swap = float(spec.os.swap_gb)
    if expected_swap > 0 and actual_swap < expected_swap - 0.25:
        drifts.append(_drift("swap_gb", expected_swap, actual_swap, SAFE))
    drop_ins = (snapshot.get("systemd") or {}).get("drop_ins") or {}
    for name, content in bundle["drop_ins"].items():
        actual = drop_ins.get(name)
        if actual is None or actual.strip() != content.strip():
            drifts.append(_drift(f"drop_in:{name}", True, False, SAFE))
    prefer = bundle["ipv4_prefer_unit"]
    if prefer is not None:
        actual_unit = snapshot.get("ipv4_prefer_unit") or {}
        ok = (
            actual_unit.get("exists")
            and actual_unit.get("active")
            and (actual_unit.get("content") or "").strip() == prefer.strip()
        )
        if not ok:
            drifts.append(
                _drift(
                    f"ipv4_prefer_unit:{spec.os.ipv4_prefer_unit}", True, False, SAFE
                )
            )


def _restart_drift(spec, snapshot, drifts):
    systemd = snapshot.get("systemd") or {}
    unit = systemd.get("unit") or {}
    env = systemd.get("env") or {}
    cgroup = spec.systemd.cgroup
    iso = spec.systemd.isolation
    if unit.get("OOMPolicy") != cgroup.oom_policy:
        drifts.append(
            _drift("unit:OOMPolicy", cgroup.oom_policy, unit.get("OOMPolicy"), RESTART)
        )
    for field, expected, actual in [
        ("unit:MemoryMax", cgroup.memory_max or "infinity", unit.get("MemoryMax")),
        ("unit:MemoryHigh", cgroup.memory_high or "infinity", unit.get("MemoryHigh")),
        (
            "unit:MemorySwapMax",
            cgroup.memory_swap_max or "infinity",
            unit.get("MemorySwapMax"),
        ),
    ]:
        if not _memory_equal(expected, actual):
            drifts.append(_drift(field, expected, actual, RESTART))
    tmpdir = spec.os.tmpdir
    if unit.get("TMPDIR") != tmpdir:
        drifts.append(_drift("unit:TMPDIR", tmpdir, unit.get("TMPDIR"), RESTART))
    elif env.get("TMPDIR") != tmpdir:
        drifts.append(_drift("unit:TMPDIR", tmpdir, env.get("TMPDIR"), RESTART))
    expected_oom = iso.control_plane_oom_score_adj or 0
    if systemd.get("oom_score_adjust", 0) != expected_oom:
        drifts.append(
            _drift(
                "oom_score_adjust",
                expected_oom,
                systemd.get("oom_score_adjust"),
                RESTART,
            )
        )
    if iso.child_scope_slice and env.get("HOUSTON_CHILD_SCOPE_SLICE") != iso.child_scope_slice:
        drifts.append(
            _drift(
                "child_scope_slice",
                iso.child_scope_slice,
                env.get("HOUSTON_CHILD_SCOPE_SLICE"),
                RESTART,
            )
        )
    if iso.worker_child_oom_score_adj is not None:
        expected_child = str(iso.worker_child_oom_score_adj)
        if env.get("HOUSTON_CHILD_OOM_SCORE_ADJUST") != expected_child:
            drifts.append(
                _drift(
                    "worker_child_oom_score_adj",
                    expected_child,
                    env.get("HOUSTON_CHILD_OOM_SCORE_ADJUST"),
                    RESTART,
                )
            )
    if (
        iso.session_isolation_mode
        and env.get("HOUSTON_SESSION_ISOLATION_MODE") != iso.session_isolation_mode
    ):
        drifts.append(
            _drift(
                "session_isolation_mode",
                iso.session_isolation_mode,
                env.get("HOUSTON_SESSION_ISOLATION_MODE"),
                RESTART,
            )
        )
    if iso.protected_processes:
        expected_protected = ",".join(iso.protected_processes)
        if env.get("HOUSTON_PROTECTED_PROCESSES") != expected_protected:
            drifts.append(
                _drift(
                    "protected_processes",
                    expected_protected,
                    env.get("HOUSTON_PROTECTED_PROCESSES"),
                    RESTART,
                )
            )
    slice_unit = systemd.get("slice") or {}
    if iso.child_scope_slice:
        expected_max = iso.child_slice_memory_max or "infinity"
        expected_high = iso.child_slice_memory_high or "infinity"
        expected_swap = iso.child_slice_memory_swap_max or "infinity"
        if not _memory_equal(expected_max, slice_unit.get("MemoryMax")):
            drifts.append(
                _drift(
                    "child_slice:MemoryMax",
                    expected_max,
                    slice_unit.get("MemoryMax"),
                    RESTART,
                )
            )
        if not _memory_equal(expected_high, slice_unit.get("MemoryHigh")):
            drifts.append(
                _drift(
                    "child_slice:MemoryHigh",
                    expected_high,
                    slice_unit.get("MemoryHigh"),
                    RESTART,
                )
            )
        if not _memory_equal(expected_swap, slice_unit.get("MemorySwapMax")):
            drifts.append(
                _drift(
                    "child_slice:MemorySwapMax",
                    expected_swap,
                    slice_unit.get("MemorySwapMax"),
                    RESTART,
                )
            )


def _health_drift(spec, snapshot, drifts):
    health = snapshot.get("healthchecks") or {}
    systemd_state = health.get("systemd_active") or {}
    for unit in spec.healthchecks.systemd_active:
        if not systemd_state.get(unit, False):
            drifts.append(
                _drift(f"health:systemd_active:{unit}", True, False, RESTART)
            )
    http_state = health.get("http_local") or {}
    for check in spec.healthchecks.http_local:
        entry = http_state.get(check.url) or {}
        status_ok = entry.get("status") == check.expect_status
        body = entry.get("json") if isinstance(entry.get("json"), dict) else {}
        json_ok = all(body.get(k) == v for k, v in check.expect_json.items())
        if not (status_ok and json_ok):
            drifts.append(
                _drift(
                    f"health:http:{check.url}",
                    check.expect_status,
                    entry.get("status"),
                    RESTART,
                )
            )
    tcp_state = health.get("tcp_local") or {}
    for addr in spec.healthchecks.tcp_local:
        if not tcp_state.get(addr, False):
            drifts.append(_drift(f"health:tcp:{addr}", True, False, RESTART))


def _replace_drift(spec, bundle, snapshot, drifts):
    runtimes = snapshot.get("runtimes") or {}
    if spec.runtimes.python_version:
        actual = runtimes.get("python_version") or ""
        if not _version_ok(spec.runtimes.python_version, actual):
            drifts.append(
                _drift("runtime:python", spec.runtimes.python_version, actual, REPLACE)
            )
    if spec.runtimes.node_version:
        actual = runtimes.get("node_version") or ""
        if not _version_ok(spec.runtimes.node_version, actual):
            drifts.append(
                _drift("runtime:node", spec.runtimes.node_version, actual, REPLACE)
            )
    if spec.runtimes.pnpm_version:
        actual = runtimes.get("pnpm_version") or ""
        if not _version_ok(spec.runtimes.pnpm_version, actual):
            drifts.append(
                _drift("runtime:pnpm", spec.runtimes.pnpm_version, actual, REPLACE)
            )
    binaries = runtimes.get("binaries") or {}
    for binary in spec.runtimes.extra_binaries:
        if not binaries.get(binary, False):
            drifts.append(_drift(f"runtime:binary:{binary}", True, False, REPLACE))
    if spec.runtimes.python_pth_file:
        pth = runtimes.get("pth") or {}
        ok = pth.get("exists") and (pth.get("content") or "").strip() == (
            spec.runtimes.python_pth_target or ""
        ).strip()
        if not ok:
            drifts.append(_drift("runtime:pth", True, False, REPLACE))
    packages = runtimes.get("python_packages") or {}
    for package in spec.runtimes.python_packages:
        if not packages.get(package, False):
            drifts.append(
                _drift(f"runtime:python_package:{package}", True, False, REPLACE)
            )
    env_keys = snapshot.get("env_keys") or {}
    for path, keys in spec.services.required_env_keys.items():
        actual_keys = env_keys.get(path) or []
        for key in keys:
            if key not in actual_keys:
                drifts.append(_drift(f"env_key:{path}:{key}", True, False, REPLACE))
    files = snapshot.get("files") or {}
    for entry in spec.services.required_files:
        actual = files.get(entry.path) or {"exists": False}
        ok = bool(actual.get("exists"))
        if ok and entry.kind and actual.get("kind") != entry.kind:
            ok = False
        if (
            ok
            and entry.mode
            and (actual.get("mode") or "").lstrip("0") != entry.mode.lstrip("0")
        ):
            ok = False
        if ok and entry.target and actual.get("target") != entry.target:
            ok = False
        if not ok:
            drifts.append(_drift(f"file:{entry.path}", True, False, REPLACE))
    runner = snapshot.get("runner") or {}
    if spec.services.runner_config_path and not runner.get("config_exists"):
        drifts.append(_drift("runner_config", True, False, REPLACE))
    repos = runner.get("repos") or {}
    for repo in spec.services.required_runner_repos:
        if not repos.get(repo, False):
            drifts.append(_drift(f"runner_repo:{repo}", True, False, REPLACE))
    services = runner.get("services") or {}
    for service in spec.services.required_runner_services:
        if not services.get(service, False):
            drifts.append(_drift(f"runner_service:{service}", True, False, RESTART))


def evaluate_drift(spec, live, snapshot=None):
    drifts = _api_drift(spec, live)
    if snapshot is None or live is None or live.get("status") != "running":
        return drifts
    bundle = render_node_bundle(spec)
    _safe_drift(spec, bundle, snapshot, drifts)
    _restart_drift(spec, snapshot, drifts)
    _health_drift(spec, snapshot, drifts)
    _replace_drift(spec, bundle, snapshot, drifts)
    return drifts


def health_failures(spec, live, snapshot):
    return [
        d
        for d in evaluate_drift(spec, live, snapshot)
        if d["field"].startswith("health:")
    ]


async def collect_node_drift(provider, spec, skip_ssh=False):
    live = await provider.find_instance(spec)
    host = (live or {}).get("host") or spec.host
    if live and not host:
        ipv4 = live.get("ipv4") or []
        host = ipv4[0] if ipv4 else None
    result = {
        "label": spec.label,
        "instance_id": (live or {}).get("id") or spec.instance_id,
        "host": host,
        "ssh_checked": False,
        "active_workload_detected": False,
        "drifts": [],
    }
    if (
        live is None
        or live.get("status") != "running"
        or skip_ssh
        or not spec.ssh_enabled
    ):
        result["drifts"] = evaluate_drift(spec, live, None)
        return result
    target = spec.model_copy(update={"host": host, "instance_id": live.get("id")})
    try:
        raw = await provider.transport.run(target, snapshot_script(spec))
        snapshot = json.loads(raw)
    except (TransportError, ValueError, TypeError):
        result["drifts"] = evaluate_drift(spec, live, None) + [
            _drift("ssh", True, False, RESTART)
        ]
        return result
    result["ssh_checked"] = True
    result["active_workload_detected"] = bool(
        snapshot.get("active_workload_detected", False)
    )
    result["drifts"] = evaluate_drift(spec, live, snapshot)
    return result

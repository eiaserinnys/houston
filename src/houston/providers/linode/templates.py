import shlex

from .spec import ResolvedNodeSpec


def _unit_name(service_name):
    return service_name if service_name.endswith(".service") else service_name + ".service"


def _environment(spec):
    env = dict(spec.systemd.environment)
    env.setdefault("TMPDIR", spec.os.tmpdir)
    return env


def _service_unit(spec):
    cgroup = spec.systemd.cgroup
    lines = [
        "[Unit]",
        "Description=Houston worker service",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"User={spec.os.user}",
        f"Group={spec.os.group}",
        f"WorkingDirectory={spec.systemd.working_dir}",
        f"ExecStart={spec.systemd.exec_start}",
        "KillMode=mixed",
        "TimeoutStopSec=120",
        "Restart=on-failure",
        f"OOMPolicy={cgroup.oom_policy}",
    ]
    if cgroup.memory_max:
        lines.append(f"MemoryMax={cgroup.memory_max}")
    if cgroup.memory_high:
        lines.append(f"MemoryHigh={cgroup.memory_high}")
    if cgroup.memory_swap_max:
        lines.append(f"MemorySwapMax={cgroup.memory_swap_max}")
    if cgroup.oom_group:
        lines.append("OOMGroup=true")
    for key, value in _environment(spec).items():
        lines.append(f'Environment="{key}={value}"')
    lines += ["", "[Install]", "WantedBy=multi-user.target", ""]
    return "\n".join(lines)


def _isolation_dropin(spec):
    cgroup = spec.systemd.cgroup
    iso = spec.systemd.isolation
    lines = ["[Service]", f"OOMPolicy={cgroup.oom_policy}"]
    if cgroup.memory_max:
        lines.append(f"MemoryMax={cgroup.memory_max}")
    if cgroup.memory_high:
        lines.append(f"MemoryHigh={cgroup.memory_high}")
    if cgroup.memory_swap_max:
        lines.append(f"MemorySwapMax={cgroup.memory_swap_max}")
    if iso.control_plane_oom_score_adj is not None:
        lines.append(f"OOMScoreAdjust={iso.control_plane_oom_score_adj}")
    if iso.session_isolation_mode:
        lines.append(
            f"Environment=HOUSTON_SESSION_ISOLATION_MODE={iso.session_isolation_mode}"
        )
    if iso.worker_child_oom_score_adj is not None:
        lines.append(
            f"Environment=HOUSTON_CHILD_OOM_SCORE_ADJUST={iso.worker_child_oom_score_adj}"
        )
    if iso.child_scope_slice:
        lines.append(f"Environment=HOUSTON_CHILD_SCOPE_SLICE={iso.child_scope_slice}")
    if iso.protected_processes:
        lines.append(
            "Environment=HOUSTON_PROTECTED_PROCESSES=" + ",".join(iso.protected_processes)
        )
    lines.append("")
    return "\n".join(lines)


def _drop_ins(spec):
    drop_ins = dict(spec.systemd.drop_ins)
    if spec.systemd.emit_isolation_dropin:
        drop_ins["30-memory-isolation.conf"] = _isolation_dropin(spec)
    return drop_ins


def _child_slice_unit(spec):
    iso = spec.systemd.isolation
    if not iso.child_scope_slice:
        return None
    lines = ["[Slice]"]
    if iso.child_slice_memory_max:
        lines.append(f"MemoryMax={iso.child_slice_memory_max}")
    if iso.child_slice_memory_high:
        lines.append(f"MemoryHigh={iso.child_slice_memory_high}")
    if iso.child_slice_memory_swap_max:
        lines.append(f"MemorySwapMax={iso.child_slice_memory_swap_max}")
    lines.append("")
    return "\n".join(lines)


def _ipv4_prefer_unit(spec):
    if not spec.os.ipv6_unreachable_prefixes:
        return None
    lines = [
        "[Unit]",
        f"Description={spec.os.ipv4_prefer_description}",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=oneshot",
        "RemainAfterExit=yes",
    ]
    for prefix in spec.os.ipv6_unreachable_prefixes:
        lines.append(f"ExecStart=/usr/sbin/ip -6 route replace unreachable {prefix}")
    for prefix in spec.os.ipv6_unreachable_prefixes:
        lines.append(
            f"ExecStop=-/usr/sbin/ip -6 route del unreachable {prefix}"
        )
    lines += ["", "[Install]", "WantedBy=multi-user.target", ""]
    return "\n".join(lines)


def _tmpfiles_conf(spec):
    return f"d {spec.os.tmpdir} 0755 {spec.os.user} {spec.os.group} 30d\n"


def _heredoc(path, content, delim):
    path = str(path)
    directory = path.rsplit("/", 1)[0] if "/" in path else "."
    tail = "" if content.endswith("\n") else "\n"
    return f"mkdir -p {shlex.quote(directory)}\ncat > {shlex.quote(path)} <<'{delim}'\n{content}{tail}{delim}\n"


def _write_bootstrap(spec):
    q = shlex.quote
    parts = ["#!/usr/bin/env bash", "set -euo pipefail", ""]
    if spec.os.packages:
        parts.append(
            "DEBIAN_FRONTEND=noninteractive apt-get update -y && "
            "DEBIAN_FRONTEND=noninteractive apt-get install -y "
            + " ".join(q(p) for p in spec.os.packages)
        )
        parts.append("")
    user, group = spec.os.user, spec.os.group
    parts += [
        f"getent group {q(group)} >/dev/null || groupadd --system {q(group)}",
        f"id -u {q(user)} >/dev/null 2>&1 || useradd --system --gid {q(group)} --create-home --shell /bin/bash {q(user)}",
        "",
    ]
    if spec.os.swap_gb > 0:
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
    if spec.os.mask_tmp_mount:
        parts += ["systemctl mask tmp.mount", ""]
    tmpfile = spec.os.resolved_tmpfiles_path
    parts += [
        _heredoc(tmpfile, _tmpfiles_conf(spec), "HOUSTON_TMPFILES"),
        f"systemd-tmpfiles --create {q(tmpfile)}",
        "",
    ]
    if spec.os.ufw_allowed_ports:
        for port in spec.os.ufw_allowed_ports:
            parts.append(f"ufw allow {q(port)}")
        parts += ["ufw --force enable", ""]
    runtime = spec.runtimes
    if runtime.python_version:
        pkg = f"python{runtime.python_version}"
        parts += [
            "DEBIAN_FRONTEND=noninteractive apt-get install -y "
            + " ".join(q(p) for p in [pkg, pkg + "-venv", "python3-pip"]),
            "",
        ]
    if runtime.node_version:
        parts += [
            "DEBIAN_FRONTEND=noninteractive apt-get install -y nodejs npm",
            "",
        ]
    if runtime.pnpm_version:
        parts += [f"npm install -g pnpm@{q(runtime.pnpm_version)}", ""]
    for binary in runtime.extra_binaries:
        parts.append(f"command -v {q(binary)} >/dev/null 2>&1 || DEBIAN_FRONTEND=noninteractive apt-get install -y {q(binary)}")
    if runtime.extra_binaries:
        parts.append("")
    if runtime.python_venv_path:
        venv_python = q(runtime.python_venv_path + "/bin/python")
        parts += [
            f"if [ ! -x {venv_python} ]; then python3 -m venv {q(runtime.python_venv_path)}; fi",
            "",
        ]
    if runtime.python_pth_file:
        pth_target = runtime.python_pth_target or ""
        pth_dir = runtime.python_pth_file.rsplit("/", 1)[0]
        parts += [
            f"mkdir -p {q(pth_dir)}",
            f"printf '%s\\n' {q(pth_target)} > {q(runtime.python_pth_file)}",
            "",
        ]
    if runtime.python_packages:
        pkgs = " ".join(q(p) for p in runtime.python_packages)
        pip = (
            shlex.quote(runtime.python_venv_path + "/bin/pip")
            if runtime.python_venv_path
            else "python3 -m pip"
        )
        parts += [f"{pip} install {pkgs}", ""]
    prefer = _ipv4_prefer_unit(spec)
    if prefer is not None:
        parts += [
            _heredoc(
                f"/etc/systemd/system/{spec.os.ipv4_prefer_unit}",
                prefer,
                "HOUSTON_IPV4",
            ),
        ]
    service = _unit_name(spec.systemd.service_name)
    unit = _service_unit(spec)
    parts += [_heredoc(f"/etc/systemd/system/{service}", unit, "HOUSTON_UNIT")]
    drop_ins = _drop_ins(spec)
    drop_dir = f"/etc/systemd/system/{service}.d"
    for name, content in drop_ins.items():
        parts.append(_heredoc(f"{drop_dir}/{name}", content, "HOUSTON_DROPIN"))
    slice_unit = _child_slice_unit(spec)
    if slice_unit is not None:
        parts.append(
            _heredoc(
                f"/etc/systemd/system/{spec.systemd.isolation.child_scope_slice}",
                slice_unit,
                "HOUSTON_SLICE",
            )
        )
    parts += ["systemctl daemon-reload", ""]
    if prefer is not None:
        parts.append(f"systemctl enable --now {q(spec.os.ipv4_prefer_unit)}")
    parts.append(f"systemctl enable --now {shlex.quote(service)}")
    parts.append("")
    if spec.services.crontabs:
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
        for cron in spec.services.crontabs:
            parts.append(
                f"apply_crontab '{cron.user}' '{cron.marker}' {shlex.quote(cron.line)}"
            )
    parts.append("")
    return "\n".join(parts)


def control_plane_plan(spec: ResolvedNodeSpec):
    env = _environment(spec)
    return {
        "control_plane_url": spec.bindings.control_plane_url
        or env.get("CONTROL_PLANE_URL"),
        "pairing_path": spec.bindings.pairing_path,
        "agent_bindings": list(spec.bindings.agent_bindings),
        "mcp_bindings": dict(spec.bindings.mcp_bindings),
        "common_sync_paths": list(spec.bindings.common_sync_paths),
        "max_concurrent": spec.bindings.max_concurrent,
        "healthchecks": spec.healthchecks.model_dump(),
        "runner_config_path": spec.services.runner_config_path,
        "required_runner_repos": list(spec.services.required_runner_repos),
        "required_runner_services": list(spec.services.required_runner_services),
    }


def render_node_bundle(spec: ResolvedNodeSpec):
    service = _unit_name(spec.systemd.service_name)
    drop_ins = _drop_ins(spec)
    return {
        "systemd_unit": _service_unit(spec),
        "drop_ins": drop_ins,
        "child_slice_unit": _child_slice_unit(spec),
        "ipv4_prefer_unit": _ipv4_prefer_unit(spec),
        "tmpfiles_conf": _tmpfiles_conf(spec),
        "bootstrap_script": _write_bootstrap(spec),
        "control_plane_plan": control_plane_plan(spec),
        "service_name": service,
    }

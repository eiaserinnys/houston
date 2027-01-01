import importlib.metadata
import importlib.util
import inspect
import json
import os
import textwrap

from .templates import _unit_name


def parse_runner_names(text, section):
    names = set()
    inside = False
    child_indent = None
    for raw in text.splitlines():
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            if stripped.startswith(section + ":"):
                inline = stripped.split(":", 1)[1].strip()
                if inline.startswith("[") and inline.endswith("]"):
                    for item in inline[1:-1].split(","):
                        item = item.strip().strip("'\"")
                        if item:
                            names.add(item)
                    return names
                inside = True
                child_indent = None
                continue
            inside = False
            child_indent = None
            continue
        if not inside:
            continue
        if child_indent is None:
            child_indent = indent
        elif indent > child_indent:
            continue
        item = stripped
        if item.startswith("-"):
            item = item[1:].strip()
            if not item:
                continue
            if ":" in item:
                key, _, value = item.partition(":")
                key = key.strip()
                value = value.strip().strip("'\"")
                if value:
                    names.add(value)
                else:
                    names.add(key)
            else:
                names.add(item.strip("'\""))
        elif ":" in item:
            key = item.split(":", 1)[0].strip().strip("'\"")
            if key:
                names.add(key)
    return names


def python_package_present(pkg):
    mapping = {
        "pillow": "PIL",
        "pyyaml": "yaml",
        "beautifulsoup4": "bs4",
        "opencv-python-headless": "cv2",
        "opencv-python": "cv2",
        "scikit-learn": "sklearn",
        "pyjwt": "jwt",
    }
    names = [pkg]
    mapped = mapping.get(pkg.lower())
    if mapped and mapped not in names:
        names.append(mapped)
    for name in names:
        try:
            found = importlib.util.find_spec(name) is not None
        except (ImportError, ValueError):
            found = False
        if found:
            return True
    try:
        importlib.metadata.distribution(pkg)
        return True
    except (importlib.metadata.PackageNotFoundError, ValueError):
        return False


def scan_workload_pids(cgroup_dir, threshold=100, read_score=None):
    if not os.path.isdir(cgroup_dir):
        return False, []
    pending = [cgroup_dir]
    pids = []
    while pending:
        current = pending.pop()
        try:
            names = os.listdir(current)
        except OSError:
            return False, pids
        if "cgroup.procs" not in names:
            return False, pids
        try:
            with open(os.path.join(current, "cgroup.procs"), encoding="utf-8") as handle:
                text = handle.read()
        except OSError:
            return False, pids
        for token in text.split():
            try:
                pid = int(token)
            except ValueError:
                continue
            if read_score is None:
                try:
                    with open(
                        "/proc/" + token + "/oom_score_adj", encoding="utf-8"
                    ) as handle:
                        score = int(handle.read().strip())
                except (OSError, ValueError):
                    score = None
            else:
                score = read_score(token)
            if score is not None and score >= threshold:
                pids.append(pid)
        for name in names:
            path = os.path.join(current, name)
            if os.path.isdir(path):
                pending.append(path)
    return True, pids


def detect_active_workload(
    control_group,
    active_state,
    threshold=100,
    cgroup_root="/sys/fs/cgroup",
    read_score=None,
):
    if not control_group:
        return not active_state, []
    readable, pids = scan_workload_pids(
        cgroup_root.rstrip("/") + "/" + control_group.lstrip("/"),
        threshold,
        read_score,
    )
    if not readable:
        return True, pids
    return bool(pids), pids


SNAPSHOT_PY = r'''
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import urllib.request

PARAMS = json.loads(__PARAMS_JSON__)
__RUNNER_PARSE__
__PACKAGE_PRESENT__
__WORKLOAD_HELPERS__


def sh(*args):
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def prop(unit, name):
    return sh("systemctl", "show", unit, "-p", name, "--value")


def norm_bytes(value):
    value = (value or "").strip()
    if value in ("", "infinity"):
        return value or "infinity"
    if value.isdigit():
        n = int(value)
        if n % (1024 ** 3) == 0:
            return f"{n // (1024 ** 3)}G"
        if n % (1024 ** 2) == 0:
            return f"{n // (1024 ** 2)}M"
        return str(n)
    return value


def parse_env(raw):
    env = {}
    for token in raw.split():
        if "=" in token:
            k, v = token.split("=", 1)
            env[k] = v.strip('"')
    return env


def read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def snapshot():
    service = PARAMS["service"]
    env = parse_env(prop(service, "Environment"))
    drop_ins = {}
    drop_dir = PARAMS["dropin_dir"]
    if os.path.isdir(drop_dir):
        for name in sorted(os.listdir(drop_dir)):
            if name.endswith(".conf"):
                drop_ins[name] = read_text(os.path.join(drop_dir, name))
    prefer = PARAMS["ipv4_unit"]
    prefer_exists = os.path.exists(prefer)
    routes = []
    for line in sh("ip", "-6", "route", "show").splitlines():
        m = re.match(r"\s*unreachable\s+([0-9a-fA-F:]+/\d+)", line)
        if m:
            routes.append(m.group(1))
    tmp_mask = False
    try:
        tmp_mask = os.readlink("/etc/systemd/system/tmp.mount") == "/dev/null"
    except OSError:
        pass
    swap_bytes = 0
    for line in read_text("/proc/swaps").splitlines()[1:]:
        parts = line.split()
        if len(parts) > 2 and parts[2].isdigit():
            swap_bytes += int(parts[2]) * 1024
    ufw_active = False
    allowed = []
    ufw_out = sh("ufw", "status")
    for line in ufw_out.splitlines():
        if line.lower().startswith("status:"):
            ufw_active = "active" in line.lower() and "inactive" not in line.lower()
        elif "ALLOW" in line:
            allowed.append(line.split()[0])
    pth_file = PARAMS["pth_file"]
    env_keys = {}
    for path in PARAMS["env_paths"]:
        keys = []
        for line in read_text(path).splitlines():
            if "=" in line and not line.strip().startswith("#"):
                keys.append(line.split("=", 1)[0].strip())
        env_keys[path] = keys
    files = {}
    for spec in PARAMS["files"]:
        path = spec["path"]
        exists = os.path.exists(path) or os.path.islink(path)
        entry = {"exists": exists, "kind": None, "mode": None, "target": None}
        if exists:
            if os.path.islink(path):
                entry["kind"] = "symlink"
                entry["target"] = os.readlink(path)
            else:
                entry["kind"] = "dir" if os.path.isdir(path) else "file"
                entry["mode"] = format(os.stat(path).st_mode & 0o777, "o")
        files[path] = entry
    crontabs = {}
    for cron in PARAMS["crontabs"]:
        listing = sh("crontab", "-l", "-u", cron["user"])
        crontabs[f"{cron['user']}:{cron['marker']}"] = cron["marker"] in listing
    py_version = sh("python3", "--version").split()[-1] if sh("python3", "--version") else ""
    node_version = sh("node", "--version").lstrip("v")
    pnpm_version = sh("pnpm", "--version")
    packages = {}
    for pkg in PARAMS["python_packages"]:
        packages[pkg] = python_package_present(pkg)
    health_systemd = {u: sh("systemctl", "is-active", u) == "active" for u in PARAMS["health_systemd"]}
    health_http = {}
    for check in PARAMS["health_http"]:
        entry = {"status": None, "json": None}
        try:
            with urllib.request.urlopen(check["url"], timeout=2) as resp:
                entry["status"] = resp.status
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    entry["json"] = json.loads(raw)
                except ValueError:
                    entry["json"] = None
        except Exception:
            pass
        health_http[check["url"]] = entry
    health_tcp = {}
    for addr in PARAMS["health_tcp"]:
        host, _, port = addr.rpartition(":")
        ok = False
        try:
            with socket.create_connection((host, int(port)), timeout=2):
                ok = True
        except Exception:
            pass
        health_tcp[addr] = ok
    runner_text = read_text(PARAMS["runner_config"]) if PARAMS["runner_config"] else ""
    config_repos = parse_runner_names(runner_text, "repos")
    config_services = parse_runner_names(runner_text, "services")
    runner_repos = {}
    for repo in PARAMS["runner_repos"]:
        found = os.path.isdir(os.path.join(PARAMS["working_dir"], repo)) or os.path.isdir(
            os.path.join(PARAMS["working_dir"], "repos", repo)
        )
        runner_repos[repo] = found or repo in config_repos
    runner_services = {}
    for name in PARAMS["runner_services"]:
        active = sh("systemctl", "is-active", name) == "active"
        short = name.removesuffix(".service")
        declared = (
            name in config_services
            or short in config_services
            or (name + ".service") in config_services
        )
        runner_services[name] = active or declared
    control_group = prop(service, "ControlGroup")
    active_state = prop(service, "ActiveState")
    threshold = int(PARAMS["workload_oom_threshold"])
    workloads, workload_pids = detect_active_workload(
        control_group, active_state, threshold
    )
    delegate_controllers = prop(service, "DelegateControllers")
    delegate_subgroup = prop(service, "DelegateSubgroup")
    main_pid = 0
    raw_main_pid = prop(service, "MainPID")
    if raw_main_pid.isdigit():
        main_pid = int(raw_main_pid)
    main_cgroup = ""
    if main_pid:
        for line in read_text("/proc/" + str(main_pid) + "/cgroup").splitlines():
            if line.startswith("0::"):
                main_cgroup = line[3:].strip()
    workload_memory_max = None
    workload_subgroup = PARAMS["workload_subgroup"]
    if workload_subgroup and control_group:
        path = (
            "/sys/fs/cgroup"
            + control_group.rstrip("/")
            + "/"
            + workload_subgroup
            + "/memory.max"
        )
        try:
            with open(path, encoding="utf-8") as handle:
                workload_memory_max = handle.read().strip()
        except OSError:
            workload_memory_max = None
    return {
        "systemd": {
            "unit": {
                "OOMPolicy": prop(service, "OOMPolicy"),
                "MemoryMax": norm_bytes(prop(service, "MemoryMax")),
                "MemoryHigh": norm_bytes(prop(service, "MemoryHigh")),
                "MemorySwapMax": norm_bytes(prop(service, "MemorySwapMax")),
                "TMPDIR": env.get("TMPDIR"),
            },
            "env": env,
            "oom_score_adjust": int(prop(service, "OOMScoreAdjust") or 0),
            "drop_ins": drop_ins,
            "control_group": control_group,
            "delegate_controllers": delegate_controllers,
            "delegate_subgroup": delegate_subgroup,
            "main_pid": main_pid,
            "main_cgroup": main_cgroup,
            "workload_memory_max": workload_memory_max,
        },
        "ipv4_prefer_unit": {
            "exists": prefer_exists,
            "content": read_text(prefer) if prefer_exists else "",
            "active": sh("systemctl", "is-active", PARAMS["ipv4_unit_name"]) == "active",
        },
        "ipv6_unreachable_routes": routes,
        "tmp_mount_masked": tmp_mask,
        "tmpfiles": read_text(PARAMS["tmpfiles"]),
        "swap_gb": round(swap_bytes / (1024 ** 3), 2),
        "ufw": {"active": ufw_active, "allowed": allowed},
        "runtimes": {
            "python_version": py_version,
            "node_version": node_version,
            "pnpm_version": pnpm_version,
            "binaries": {b: shutil.which(b) is not None for b in PARAMS["binaries"]},
            "pth": {
                "exists": os.path.exists(pth_file) if pth_file else False,
                "content": read_text(pth_file).strip() if pth_file else "",
            },
            "python_packages": packages,
        },
        "env_keys": env_keys,
        "files": files,
        "crontabs": crontabs,
        "runner": {
            "config_exists": bool(PARAMS["runner_config"]) and os.path.exists(PARAMS["runner_config"]),
            "repos": runner_repos,
            "services": runner_services,
        },
        "healthchecks": {
            "systemd_active": health_systemd,
            "http_local": health_http,
            "tcp_local": health_tcp,
        },
        "active_workload_detected": workloads,
        "active_workloads": workload_pids,
    }


print(json.dumps(snapshot()))
'''


def snapshot_params(spec):
    service = _unit_name(spec.systemd.service_name)
    return {
        "service": service,
        "dropin_dir": f"/etc/systemd/system/{service}.d",
        "workload_subgroup": spec.systemd.isolation.workload_subgroup or "",
        "ipv4_unit": f"/etc/systemd/system/{spec.os.ipv4_prefer_unit}",
        "ipv4_unit_name": spec.os.ipv4_prefer_unit,
        "tmpfiles": spec.os.resolved_tmpfiles_path,
        "workload_oom_threshold": 100,
        "env_paths": list(spec.services.required_env_keys),
        "files": [f.model_dump() for f in spec.services.required_files],
        "crontabs": [
            {"user": c.user, "marker": c.marker} for c in spec.services.crontabs
        ],
        "pth_file": spec.runtimes.python_pth_file or "",
        "python_packages": list(spec.runtimes.python_packages),
        "binaries": list(spec.runtimes.extra_binaries),
        "health_systemd": list(spec.healthchecks.systemd_active),
        "health_http": [h.model_dump() for h in spec.healthchecks.http_local],
        "health_tcp": list(spec.healthchecks.tcp_local),
        "runner_config": spec.services.runner_config_path or "",
        "runner_repos": list(spec.services.required_runner_repos),
        "runner_services": list(spec.services.required_runner_services),
        "working_dir": spec.systemd.working_dir,
    }


def snapshot_script(spec):
    params = json.dumps(snapshot_params(spec))
    parser = textwrap.dedent(inspect.getsource(parse_runner_names)).strip()
    package_present = textwrap.dedent(inspect.getsource(python_package_present)).strip()
    workload_helpers = "\n\n".join(
        textwrap.dedent(inspect.getsource(function)).strip()
        for function in (scan_workload_pids, detect_active_workload)
    )
    body = (
        SNAPSHOT_PY.replace("__RUNNER_PARSE__", parser)
        .replace("__PACKAGE_PRESENT__", package_present)
        .replace("__WORKLOAD_HELPERS__", workload_helpers)
        .replace("__PARAMS_JSON__", repr(params))
    )
    return "python3 - <<'HOUSTON_SNAPSHOT_PY'\n" + body.strip() + "\nHOUSTON_SNAPSHOT_PY\n"

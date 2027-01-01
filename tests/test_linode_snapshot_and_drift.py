import copy
import json

from houston.cli import main
from houston.client import HoustonClient
from houston.core.config import LinodeGuardrailConfig
from houston.providers.linode.apply import render_apply_script
from houston.providers.linode.destroyer import protection_reasons
from houston.providers.linode.drift import evaluate_drift
from houston.providers.linode.snapshot import (
    detect_active_workload,
    parse_runner_names,
    snapshot_params,
    snapshot_script,
)
from houston.providers.linode.spec import LinodeInventory
from houston.providers.linode.templates import render_node_bundle

PROFILE = {
    "instance": {
        "region": "us-east",
        "type": "g6-standard-2",
        "image": "linode/debian12",
        "tags": ["worker"],
        "hourly_usd": 0.1,
    },
    "os": {
        "user": "worker",
        "group": "worker",
        "swap_gb": 4,
        "ufw_allowed_ports": ["22/tcp"],
        "ipv6_unreachable_prefixes": ["2001:db8:10::/48"],
    },
    "systemd": {
        "service_name": "haniel.service",
        "working_dir": "/home/worker/runner",
        "drop_ins": {"10-custom.conf": "[Service]\nLimitNOFILE=65536\n"},
        "cgroup": {
            "oom_policy": "continue",
            "memory_max": "13.5G",
            "memory_high": "12.5G",
            "memory_swap_max": "2G",
        },
        "isolation": {
            "control_plane_oom_score_adj": -500,
            "delegate_controllers": ["memory", "pids"],
            "delegate_subgroup": "control",
            "workload_subgroup": "workload",
            "workload_memory_max": "10G",
            "workload_memory_max_env": "WORKLOAD_MEMORY_MAX",
        },
    },
    "services": {
        "runner_config_path": "/home/worker/runner/config.yaml",
        "required_runner_repos": ["houston"],
        "required_runner_services": ["haniel.service"],
    },
    "healthchecks": {"systemd_active": ["haniel.service"]},
}

INVENTORY = {
    "profiles": {"standard": PROFILE},
    "nodes": [
        {
            "label": "worker-01",
            "profile": "standard",
            "instance_id": 101,
            "host": "192.0.2.11",
        },
        {"label": "label-01", "profile": "standard"},
        {
            "label": "persistent-01",
            "profile": "standard",
            "role": "persistent",
            "protected": True,
            "instance_id": 200,
            "host": "192.0.2.20",
        },
    ],
}


def live_instance(id, label, host, **overrides):
    base = {
        "id": id,
        "label": label,
        "status": "running",
        "region": "us-east",
        "type": "g6-standard-2",
        "tags": ["worker"],
        "backups_enabled": False,
        "ipv4": [host],
    }
    return base | overrides


def snapshot_for(spec, **patch):
    bundle = render_node_bundle(spec)
    iso = spec.systemd.isolation
    control_group = "/system.slice/" + bundle["service_name"]
    env = {"TMPDIR": spec.os.tmpdir}
    if iso.workload_memory_max_env and iso.workload_memory_max:
        env[iso.workload_memory_max_env] = iso.workload_memory_max
    snap = {
        "systemd": {
            "unit": {
                "OOMPolicy": spec.systemd.cgroup.oom_policy,
                "MemoryMax": spec.systemd.cgroup.memory_max or "infinity",
                "MemoryHigh": spec.systemd.cgroup.memory_high or "infinity",
                "MemorySwapMax": spec.systemd.cgroup.memory_swap_max or "infinity",
                "TMPDIR": spec.os.tmpdir,
            },
            "env": env,
            "oom_score_adjust": iso.control_plane_oom_score_adj or 0,
            "drop_ins": dict(bundle["drop_ins"]),
            "control_group": control_group,
            "delegate_controllers": " ".join(iso.delegate_controllers),
            "delegate_subgroup": iso.delegate_subgroup,
            "main_pid": 4321,
            "main_cgroup": (
                control_group + "/" + iso.delegate_subgroup
                if iso.delegate_subgroup
                else control_group
            ),
            "workload_memory_max": (
                iso.workload_memory_max if iso.workload_subgroup else None
            ),
        },
        "ipv4_prefer_unit": {
            "exists": bundle["ipv4_prefer_unit"] is not None,
            "content": bundle["ipv4_prefer_unit"] or "",
            "active": bundle["ipv4_prefer_unit"] is not None,
        },
        "ipv6_unreachable_routes": list(spec.os.ipv6_unreachable_prefixes),
        "tmp_mount_masked": bool(spec.os.mask_tmp_mount),
        "tmpfiles": bundle["tmpfiles_conf"],
        "swap_gb": float(spec.os.swap_gb),
        "ufw": {"active": True, "allowed": list(spec.os.ufw_allowed_ports)},
        "runtimes": {
            "python_version": "",
            "node_version": "",
            "pnpm_version": "",
            "binaries": {},
            "pth": {"exists": False, "content": ""},
            "python_packages": {},
        },
        "env_keys": {},
        "files": {},
        "crontabs": {},
        "runner": {
            "config_exists": True,
            "repos": {r: True for r in spec.services.required_runner_repos},
            "services": {s: True for s in spec.services.required_runner_services},
        },
        "healthchecks": {
            "systemd_active": {
                u: True for u in spec.healthchecks.systemd_active
            },
            "http_local": {},
            "tcp_local": {},
        },
        "active_workload_detected": False,
    }
    for path, value in patch.items():
        cur = snap
        keys = path.split(".")
        for key in keys[:-1]:
            cur = cur[key]
        cur[keys[-1]] = value
    return snap


def test_protection_reasons_use_live_identity():
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("label-01")
    guardrails = LinodeGuardrailConfig(
        protected_ids=[302], protected_labels=["renamed-live"]
    )
    reasons = protection_reasons(
        spec, {"id": 302, "label": "renamed-live", "tags": []}, guardrails
    )
    assert "protected_id" in reasons and "protected_label" in reasons


def test_decimal_memory_limits_compare_by_bytes():
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    live = live_instance(101, "worker-01", "192.0.2.11")
    for value in ("14495514624", "13824M", "13.5G"):
        snap = snapshot_for(spec, **{"systemd.unit.MemoryMax": value})
        assert evaluate_drift(spec, live, snap) == [], value
    snap = snapshot_for(spec)
    snap["systemd"]["unit"]["MemoryHigh"] = "12800M"
    snap["systemd"]["unit"]["MemorySwapMax"] = "2048M"
    snap["systemd"]["workload_memory_max"] = "10737418240"
    assert evaluate_drift(spec, live, snap) == []
    snap["systemd"]["unit"]["MemoryMax"] = "8G"
    snap["systemd"]["workload_memory_max"] = "8G"
    fields = {d["field"] for d in evaluate_drift(spec, live, snap)}
    assert "unit:MemoryMax" in fields
    assert "workload_memory_max" in fields


def test_swap_only_drifts_when_below_declared_minus_margin():
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    live = live_instance(101, "worker-01", "192.0.2.11")
    assert evaluate_drift(spec, live, snapshot_for(spec, swap_gb=4.48)) == []
    short = snapshot_for(spec, swap_gb=3.0)
    assert "swap_gb" in {d["field"] for d in evaluate_drift(spec, live, short)}

    profile = copy.deepcopy(PROFILE)
    profile["os"]["swap_gb"] = 0
    inv0 = LinodeInventory.model_validate(
        {
            "profiles": {"plain": profile},
            "nodes": [
                {
                    "label": "plain-01",
                    "profile": "plain",
                    "instance_id": 555,
                    "host": "192.0.2.55",
                }
            ],
        }
    )
    spec0 = inv0.resolve_node("plain-01")
    live0 = live_instance(555, "plain-01", "192.0.2.55")
    assert evaluate_drift(spec0, live0, snapshot_for(spec0, swap_gb=0.48)) == []


def test_custom_os_paths_and_isolation_dropin_toggle():
    profile = copy.deepcopy(PROFILE)
    profile["os"]["tmpfiles_path"] = "/etc/tmpfiles.d/custom-tmp.conf"
    profile["os"]["ipv4_prefer_unit"] = "google-ipv4-prefer.service"
    profile["systemd"]["emit_isolation_dropin"] = False
    inv = LinodeInventory.model_validate(
        {
            "profiles": {"custom": profile},
            "nodes": [
                {
                    "label": "custom-01",
                    "profile": "custom",
                    "instance_id": 601,
                    "host": "192.0.2.60",
                }
            ],
        }
    )
    spec = inv.resolve_node("custom-01")
    bundle = render_node_bundle(spec)
    assert "30-memory-isolation.conf" not in bundle["drop_ins"]
    assert list(bundle["drop_ins"]) == ["10-custom.conf"]
    script = bundle["bootstrap_script"]
    assert "/etc/tmpfiles.d/custom-tmp.conf" in script
    assert "/etc/systemd/system/google-ipv4-prefer.service" in script
    assert "systemctl enable --now google-ipv4-prefer.service" in script
    assert "haniel.service.d/30-memory-isolation.conf" not in script
    assert "/etc/systemd/system/ipv4-prefer.service" not in script
    assert "systemctl enable --now ipv4-prefer.service" not in script
    params = snapshot_params(spec)
    assert params["tmpfiles"] == "/etc/tmpfiles.d/custom-tmp.conf"
    assert params["ipv4_unit"] == "/etc/systemd/system/google-ipv4-prefer.service"
    assert params["ipv4_unit_name"] == "google-ipv4-prefer.service"
    applied = render_apply_script(
        spec, ["tmpfiles", "ipv4_prefer_unit:google-ipv4-prefer.service"]
    )
    assert "/etc/tmpfiles.d/custom-tmp.conf" in applied
    assert "/etc/systemd/system/google-ipv4-prefer.service" in applied
    assert "systemctl enable --now google-ipv4-prefer.service" in applied
    live = live_instance(601, "custom-01", "192.0.2.60")
    snap = snapshot_for(spec)
    assert evaluate_drift(spec, live, snap) == []
    snap["ipv4_prefer_unit"]["content"] = "stale\n"
    fields = {d["field"] for d in evaluate_drift(spec, live, snap)}
    assert "ipv4_prefer_unit:google-ipv4-prefer.service" in fields


def test_snapshot_script_contract_for_routes_workload_and_runner():
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    script = snapshot_script(spec)
    assert 'sh("ip", "-6", "route", "show")' in script
    assert '"type", "unreachable"' not in script
    assert "ControlGroup" in script
    assert "cgroup.procs" in script
    assert "/oom_score_adj" in script
    assert "workload_oom_threshold" in script
    assert "parse_runner_names" in script
    assert "runner_config" in script
    assert "DelegateControllers" in script
    assert "DelegateSubgroup" in script
    assert "workload_subgroup" in script
    assert "memory.max" in script
    assert ".slice" not in script
    body = script.split("\n", 1)[1].rsplit("\nHOUSTON_SNAPSHOT_PY", 1)[0]
    compile(body, "houston_snapshot.py", "exec")


def test_delegate_and_workload_drift_checks():
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    live = live_instance(101, "worker-01", "192.0.2.11")

    snap = snapshot_for(spec)
    snap["systemd"]["delegate_controllers"] = "pids memory"
    assert evaluate_drift(spec, live, snap) == []

    snap = snapshot_for(spec)
    snap["systemd"]["delegate_controllers"] = "memory"
    fields = {d["field"]: d for d in evaluate_drift(spec, live, snap)}
    assert fields["delegate_controllers"]["severity"] == "restart_required"

    snap = snapshot_for(spec)
    snap["systemd"]["delegate_subgroup"] = "other"
    fields = {d["field"]: d for d in evaluate_drift(spec, live, snap)}
    assert fields["delegate_subgroup"]["severity"] == "restart_required"

    snap = snapshot_for(spec)
    snap["systemd"]["main_cgroup"] = "/system.slice/haniel.service"
    fields = {d["field"]: d for d in evaluate_drift(spec, live, snap)}
    assert fields["main_pid_cgroup"]["severity"] == "restart_required"
    assert "delegate_controllers" not in fields
    assert "delegate_subgroup" not in fields

    snap = snapshot_for(spec)
    snap["systemd"]["workload_memory_max"] = "8G"
    fields = {d["field"]: d for d in evaluate_drift(spec, live, snap)}
    assert fields["workload_memory_max"]["severity"] == "restart_required"

    snap = snapshot_for(spec)
    snap["systemd"]["workload_memory_max"] = None
    fields = {d["field"]: d for d in evaluate_drift(spec, live, snap)}
    assert fields["workload_memory_max"]["severity"] == "restart_required"

    snap = snapshot_for(spec)
    snap["systemd"]["env"].pop("WORKLOAD_MEMORY_MAX")
    fields = {d["field"]: d for d in evaluate_drift(spec, live, snap)}
    assert fields["workload_memory_max_env"]["severity"] == "restart_required"


def test_workload_detection_walks_subgroups_and_treats_unreadable_as_active(
    tmp_path,
):
    root = tmp_path / "cgroup"
    service = root / "system.slice" / "haniel.service"
    (service / "control").mkdir(parents=True)
    (service / "workload" / "job").mkdir(parents=True)
    (service / "cgroup.procs").write_text("")
    (service / "control" / "cgroup.procs").write_text("")
    (service / "workload" / "cgroup.procs").write_text("")
    (service / "workload" / "job" / "cgroup.procs").write_text("1234\n5678\n")

    active, pids = detect_active_workload(
        "/system.slice/haniel.service",
        "active",
        100,
        cgroup_root=str(root),
        read_score=lambda pid: {"1234": 200, "5678": 0}.get(pid, 0),
    )
    assert active is True
    assert pids == [1234]

    active, pids = detect_active_workload(
        "/system.slice/haniel.service",
        "active",
        100,
        cgroup_root=str(root),
        read_score=lambda pid: 0,
    )
    assert active is False
    assert pids == []

    active, _ = detect_active_workload(
        "/system.slice/missing.service", "active", 100, cgroup_root=str(root)
    )
    assert active is True

    active, _ = detect_active_workload(
        "", "active", 100, cgroup_root=str(root)
    )
    assert active is False

    active, _ = detect_active_workload("", "", 100, cgroup_root=str(root))
    assert active is True

    broken = root / "system.slice" / "broken.service"
    broken.mkdir(parents=True)
    active, _ = detect_active_workload(
        "/system.slice/broken.service", "active", 100, cgroup_root=str(root)
    )
    assert active is True


def test_python_package_detection_handles_mapping_and_distributions(
    tmp_path, monkeypatch
):
    import importlib

    from houston.providers.linode import snapshot as snapshot_module

    assert snapshot_module.python_package_present("pyyaml") is True
    assert snapshot_module.python_package_present("yaml") is True
    assert snapshot_module.python_package_present("pytest-asyncio") is True
    assert snapshot_module.python_package_present("not-a-real-package-xyz") is False
    (tmp_path / "cv2.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    assert snapshot_module.python_package_present("opencv-python-headless") is True
    spec = LinodeInventory.model_validate(INVENTORY).resolve_node("worker-01")
    script = snapshot_script(spec)
    assert "importlib.metadata" in script
    assert "importlib.metadata.distribution(" in script
    for name in (
        "pillow",
        "PIL",
        "pyyaml",
        "yaml",
        "beautifulsoup4",
        "bs4",
        "opencv-python",
        "cv2",
        "scikit-learn",
        "sklearn",
        "pyjwt",
        "jwt",
    ):
        assert name in script


def test_runner_config_section_parser():
    text = (
        "repos:\n"
        "  houston:\n"
        "    path: /srv/houston\n"
        "  runner:\n"
        "    path: /srv/runner\n"
        "services:\n"
        "  - name: haniel.service\n"
        "    cmd: run\n"
        "  - other.service\n"
    )
    assert parse_runner_names(text, "repos") == {"houston", "runner"}
    assert parse_runner_names(text, "services") == {
        "haniel.service",
        "other.service",
    }
    inline = "repos: [houston, runner]\nservices: []\n"
    assert parse_runner_names(inline, "repos") == {"houston", "runner"}
    assert parse_runner_names(inline, "services") == set()


def test_cli_scale_execute_dry_run_flags(monkeypatch, capsys):
    calls = []

    def fake(self, demand, reason="autoscale", nodes=None, dry_run=True):
        calls.append(
            {"demand": demand, "reason": reason, "nodes": nodes, "dry_run": dry_run}
        )
        return {"dry_run": dry_run}

    monkeypatch.setattr(HoustonClient, "linode_scale_execute", fake)
    monkeypatch.setenv("HOUSTON_URL", "https://example.com")
    monkeypatch.setenv("HOUSTON_TOKEN", "token")
    main(["linode", "scale-execute", "--queued", "5"])
    assert json.loads(capsys.readouterr().out) == {"dry_run": True}
    assert calls[-1] == {
        "demand": {"queued": 5, "running": 0},
        "reason": "autoscale",
        "nodes": None,
        "dry_run": True,
    }
    main(
        ["linode", "scale-execute", "--queued", "5", "--no-dry-run", "--reason", "grow"]
    )
    assert json.loads(capsys.readouterr().out) == {"dry_run": False}
    assert calls[-1]["dry_run"] is False and calls[-1]["reason"] == "grow"


def test_profile_without_isolation_fields_renders_and_drifts_unchanged():
    profile = {
        "instance": PROFILE["instance"],
        "systemd": {"service_name": "haniel.service"},
    }
    inv = LinodeInventory.model_validate(
        {
            "profiles": {"plain": profile},
            "nodes": [
                {
                    "label": "worker-09",
                    "profile": "plain",
                    "instance_id": 109,
                    "host": "192.0.2.19",
                }
            ],
        }
    )
    spec = inv.resolve_node("worker-09")
    bundle = render_node_bundle(spec)
    assert (
        bundle["drop_ins"]["30-memory-isolation.conf"]
        == "[Service]\nOOMPolicy=continue\n"
    )
    assert (
        "Description=Houston worker service" in bundle["systemd_unit"]
    )
    assert "RestartSec" not in bundle["systemd_unit"]
    assert not any("slice" in key.lower() for key in bundle)
    live = live_instance(109, "worker-09", "192.0.2.19")
    assert evaluate_drift(spec, live, snapshot_for(spec)) == []
    snap = snapshot_for(spec)
    snap["systemd"]["drop_ins"]["30-memory-isolation.conf"] = (
        "[Service]\nOOMPolicy=kill\n"
    )
    fields = {d["field"]: d for d in evaluate_drift(spec, live, snap)}
    assert fields["drop_in:30-memory-isolation.conf"]["severity"] == "restart_required"

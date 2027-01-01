import copy
import subprocess

import pytest
from pydantic import ValidationError

from houston.providers.linode.apply import render_apply_script
from houston.providers.linode.spec import LinodeInventory
from houston.providers.linode.templates import render_node_bundle

PROFILE = {
    "instance": {
        "region": "us-east",
        "type": "g6-standard-2",
        "image": "linode/debian12",
        "backups_enabled": True,
        "tags": ["worker"],
        "hourly_usd": 0.12,
    },
    "os": {
        "user": "worker",
        "group": "worker",
        "packages": ["git", "curl"],
        "swap_gb": 4,
        "tmpdir": "/var/tmp/worker",
        "ufw_allowed_ports": ["22/tcp", "4105/tcp"],
        "ipv6_unreachable_prefixes": ["2001:db8:10::/48", "2001:db8:20::/48"],
    },
    "systemd": {
        "service_name": "haniel.service",
        "working_dir": "/home/worker/runner",
        "exec_start": "/usr/bin/env runner",
        "environment": {
            "CONTROL_PLANE_URL": "https://cp.example.com",
            "MAX_CONCURRENT": "8",
        },
        "drop_ins": {"10-custom.conf": "[Service]\nLimitNOFILE=65536\n"},
        "cgroup": {
            "oom_policy": "continue",
            "memory_max": "13.5G",
            "memory_high": "12G",
            "memory_swap_max": "2G",
            "oom_group": True,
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
    "runtimes": {
        "python_version": "3.11",
        "node_version": "20",
        "pnpm_version": "9.0.0",
        "python_venv_path": "/home/worker/runner/.venv",
        "python_pth_file": "/home/worker/runner/.venv/lib/python3.11/site-packages/houston.pth",
        "python_pth_target": "/opt/houston/src",
        "python_packages": ["pyyaml", "httpx"],
        "extra_binaries": ["git"],
    },
    "services": {
        "required_env_keys": {
            "/home/worker/.config/houston/worker.env": [
                "CONTROL_PLANE_URL",
                "HOUSTON_TOKEN",
            ]
        },
        "required_files": [
            {
                "path": "/home/worker/runner/config.yaml",
                "kind": "file",
                "mode": "600",
            },
            {
                "path": "/home/worker/runner/current",
                "kind": "symlink",
                "target": "/home/worker/runner/releases/1",
            },
        ],
        "crontabs": [
            {
                "user": "worker",
                "marker": "houston-sync",
                "line": "*/5 * * * * /home/worker/runner/sync.sh # houston-sync",
            }
        ],
        "runner_config_path": "/home/worker/runner/config.yaml",
        "required_runner_repos": ["houston", "runner"],
        "required_runner_services": ["haniel.service"],
    },
    "bindings": {
        "control_plane_url": "https://cp.example.com",
        "pairing_path": "/home/worker/.config/houston/pairing.json",
        "agent_bindings": ["roselin", "blossom"],
        "mcp_bindings": {"atom": "https://atom.example.com"},
        "common_sync_paths": ["rules", "skills"],
        "max_concurrent": 6,
    },
    "healthchecks": {
        "systemd_active": ["haniel.service"],
        "http_local": [
            {
                "url": "http://127.0.0.1:4105/health",
                "expect_status": 200,
                "expect_json": {"ok": True},
            }
        ],
        "tcp_local": ["127.0.0.1:4105"],
        "routes_v6_unreachable": ["2001:db8:10::/48"],
    },
}

MINIMAL = {
    "instance": {
        "region": "us-east",
        "type": "g6-nanode-1",
        "image": "linode/debian12",
    }
}


def inventory():
    return LinodeInventory.model_validate(
        {
            "profiles": {"standard": PROFILE, "minimal": MINIMAL},
            "nodes": [
                {"label": "worker-01", "profile": "standard", "tags": ["pool-a"]},
                {
                    "label": "worker-02",
                    "profile": "standard",
                    "role": "persistent",
                    "protected": True,
                    "overrides": {
                        "instance": {"tags": ["worker", "override"], "hourly_usd": 0.2},
                        "systemd": {
                            "environment": {
                                "CONTROL_PLANE_URL": "https://cp2.example.com"
                            },
                            "cgroup": {"memory_high": "11G"},
                        },
                    },
                },
                {"label": "mini-01", "profile": "minimal"},
            ],
        }
    )


def test_resolve_deep_merge():
    inv = inventory()
    first = inv.resolve_node("worker-01")
    assert first.instance.region == "us-east"
    assert first.instance.hourly_usd == 0.12
    assert first.tags == ["worker", "pool-a"]
    assert first.systemd.environment == {
        "CONTROL_PLANE_URL": "https://cp.example.com",
        "MAX_CONCURRENT": "8",
    }
    second = inv.resolve_node("worker-02")
    assert second.systemd.environment == {
        "CONTROL_PLANE_URL": "https://cp2.example.com",
        "MAX_CONCURRENT": "8",
    }
    assert second.systemd.cgroup.memory_max == "13.5G"
    assert second.systemd.cgroup.memory_high == "11G"
    assert second.systemd.isolation.control_plane_oom_score_adj == -500
    assert second.instance.tags == ["worker", "override"]
    assert second.tags == ["worker", "override"]
    assert second.instance.hourly_usd == 0.2
    assert second.role == "persistent" and second.protected is True
    with pytest.raises(KeyError):
        inv.resolve_node("missing-01")


def test_render_memory_isolation():
    spec = inventory().resolve_node("worker-02")
    bundle = render_node_bundle(spec)
    unit = bundle["systemd_unit"]
    for line in [
        "OOMPolicy=continue",
        "MemoryMax=13.5G",
        "MemoryHigh=11G",
        "MemorySwapMax=2G",
        "OOMGroup=true",
        "WorkingDirectory=/home/worker/runner",
        "ExecStart=/usr/bin/env runner",
        'Environment="CONTROL_PLANE_URL=https://cp2.example.com"',
        'Environment="TMPDIR=/var/tmp/worker"',
        "KillMode=mixed",
        "TimeoutStopSec=120",
        "Restart=on-failure",
    ]:
        assert line in unit, line
    confinement = bundle["drop_ins"]["30-memory-isolation.conf"]
    for line in [
        "OOMPolicy=continue",
        "MemoryMax=13.5G",
        "MemoryHigh=11G",
        "MemorySwapMax=2G",
        "OOMScoreAdjust=-500",
        "Delegate=memory pids",
        "DelegateSubgroup=control",
        "Environment=WORKLOAD_MEMORY_MAX=10G",
    ]:
        assert line in confinement, line
    assert "Environment=HOUSTON_" not in confinement
    assert "Environment=HOUSTON_" not in unit
    assert "LimitNOFILE=65536" in bundle["drop_ins"]["10-custom.conf"]
    assert ".slice" not in bundle["bootstrap_script"]
    assert "[Slice]" not in bundle["bootstrap_script"]
    assert not any("slice" in key.lower() for key in bundle)
    assert bundle["tmpfiles_conf"] == "d /var/tmp/worker 0755 worker worker 30d\n"
    prefer = bundle["ipv4_prefer_unit"]
    assert "Type=oneshot" in prefer
    assert "ExecStart=/usr/sbin/ip -6 route replace unreachable 2001:db8:10::/48" in prefer
    assert "ExecStart=/usr/sbin/ip -6 route replace unreachable 2001:db8:20::/48" in prefer


def test_render_minimal_omits_optional_units():
    spec = inventory().resolve_node("mini-01")
    bundle = render_node_bundle(spec)
    assert bundle["ipv4_prefer_unit"] is None
    assert list(bundle["drop_ins"]) == ["30-memory-isolation.conf"]
    dropin = bundle["drop_ins"]["30-memory-isolation.conf"]
    assert "OOMScoreAdjust" not in dropin
    assert "Delegate" not in dropin
    assert "Environment=" not in dropin
    assert not any("slice" in key.lower() for key in bundle)
    assert ".slice" not in bundle["bootstrap_script"]
    assert "Description=Houston worker service" in bundle["systemd_unit"]
    assert "RestartSec=" not in bundle["systemd_unit"]


def test_bootstrap_and_plan(tmp_path):
    spec = inventory().resolve_node("worker-01")
    bundle = render_node_bundle(spec)
    assert bundle == render_node_bundle(spec)
    script = bundle["bootstrap_script"]
    markers = [
        "apt-get install",
        "groupadd",
        "useradd",
        "swapfile",
        "tmp.mount",
        "tmpfiles.d/worker-tmp.conf",
        "ufw allow",
        "ipv4-prefer.service",
        "haniel.service",
        "daemon-reload",
        "apply_crontab",
    ]
    positions = [script.find(m) for m in markers]
    assert all(p >= 0 for p in positions), list(zip(markers, positions))
    assert positions == sorted(positions)
    assert 'apply_crontab \'worker\' \'houston-sync\'' in script
    assert "grep -Fq" in script
    assert "swapon --show" in script
    assert "getent group" in script
    assert "systemctl mask tmp.mount" in script
    path = tmp_path / "bootstrap.sh"
    path.write_text(script)
    result = subprocess.run(
        ["bash", "-n", str(path)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    plan = bundle["control_plane_plan"]
    assert plan["pairing_path"] == "/home/worker/.config/houston/pairing.json"
    assert plan["agent_bindings"] == ["roselin", "blossom"]
    assert plan["mcp_bindings"] == {"atom": "https://atom.example.com"}
    assert plan["common_sync_paths"] == ["rules", "skills"]
    assert plan["max_concurrent"] == 6
    assert plan["healthchecks"]["systemd_active"] == ["haniel.service"]


def test_ssh_enabled_defaults_to_role_and_honours_override():
    inv = LinodeInventory.model_validate(
        {
            "profiles": {"standard": PROFILE},
            "nodes": [
                {"label": "worker-01", "profile": "standard"},
                {
                    "label": "persistent-01",
                    "profile": "standard",
                    "role": "persistent",
                },
                {
                    "label": "persistent-ssh-01",
                    "profile": "standard",
                    "role": "persistent",
                    "ssh_enabled": True,
                },
                {
                    "label": "worker-nossh-01",
                    "profile": "standard",
                    "ssh_enabled": False,
                },
            ],
        }
    )
    assert inv.resolve_node("worker-01").ssh_enabled is True
    assert inv.resolve_node("persistent-01").ssh_enabled is False
    assert inv.resolve_node("persistent-ssh-01").ssh_enabled is True
    assert inv.resolve_node("worker-nossh-01").ssh_enabled is False
    assert inv.resolve_target("new-01", "standard").ssh_enabled is True
    assert (
        inv.resolve_target("new-02", "standard", role="persistent").ssh_enabled
        is False
    )


def test_render_service_identity_and_ipv4_prefer_description():
    profile = copy.deepcopy(PROFILE)
    profile["os"]["ipv4_prefer_description"] = "Custom IPv4 preference"
    inv = LinodeInventory.model_validate(
        {
            "profiles": {"standard": profile},
            "nodes": [{"label": "worker-01", "profile": "standard"}],
        }
    )
    spec = inv.resolve_node("worker-01")
    bundle = render_node_bundle(spec)
    unit = bundle["systemd_unit"]
    assert "User=worker" in unit
    assert "Group=worker" in unit
    prefer = bundle["ipv4_prefer_unit"]
    assert "Description=Custom IPv4 preference" in prefer
    for prefix in ["2001:db8:10::/48", "2001:db8:20::/48"]:
        assert f"ExecStop=-/usr/sbin/ip -6 route del unreachable {prefix}" in prefer


def test_render_default_ipv4_prefer_description_and_exec_stop():
    spec = inventory().resolve_node("worker-01")
    prefer = render_node_bundle(spec)["ipv4_prefer_unit"]
    assert (
        "Description=Prefer IPv4 by blackholing selected IPv6 prefixes" in prefer
    )
    assert (
        "ExecStop=-/usr/sbin/ip -6 route del unreachable 2001:db8:10::/48" in prefer
    )
    assert (
        "ExecStop=-/usr/sbin/ip -6 route del unreachable 2001:db8:20::/48" in prefer
    )


def test_bootstrap_venv_creation_fails_loudly():
    spec = inventory().resolve_node("worker-01")
    script = render_node_bundle(spec)["bootstrap_script"]
    assert (
        "if [ ! -x /home/worker/runner/.venv/bin/python ]; then "
        "python3 -m venv /home/worker/runner/.venv; fi"
    ) in script
    assert "/bin/python -m venv" not in script
    assert "2>/dev/null || true" not in script


def test_delegated_isolation_render_and_validation():
    spec = inventory().resolve_node("worker-01")
    bundle = render_node_bundle(spec)
    dropin = bundle["drop_ins"]["30-memory-isolation.conf"]
    assert "Delegate=memory pids" in dropin
    assert "DelegateSubgroup=control" in dropin
    assert "Environment=WORKLOAD_MEMORY_MAX=10G" in dropin
    assert "Environment=HOUSTON_" not in dropin
    assert ".slice" not in bundle["bootstrap_script"]
    assert "[Slice]" not in bundle["bootstrap_script"]
    assert not any("slice" in key.lower() for key in bundle)

    invalid_profiles = []
    fractional = copy.deepcopy(PROFILE)
    fractional["systemd"]["isolation"]["workload_memory_max"] = "13.5G"
    invalid_profiles.append(fractional)
    zero = copy.deepcopy(PROFILE)
    zero["systemd"]["isolation"]["workload_memory_max"] = "0G"
    invalid_profiles.append(zero)
    bad_unit = copy.deepcopy(PROFILE)
    bad_unit["systemd"]["isolation"]["workload_memory_max"] = "10T"
    invalid_profiles.append(bad_unit)
    missing_env = copy.deepcopy(PROFILE)
    del missing_env["systemd"]["isolation"]["workload_memory_max_env"]
    invalid_profiles.append(missing_env)
    missing_subgroup = copy.deepcopy(PROFILE)
    del missing_subgroup["systemd"]["isolation"]["workload_subgroup"]
    invalid_profiles.append(missing_subgroup)
    missing_delegate = copy.deepcopy(PROFILE)
    del missing_delegate["systemd"]["isolation"]["delegate_subgroup"]
    invalid_profiles.append(missing_delegate)
    for profile in invalid_profiles:
        with pytest.raises(ValidationError):
            LinodeInventory.model_validate(
                {
                    "profiles": {"standard": profile},
                    "nodes": [{"label": "worker-01", "profile": "standard"}],
                }
            )


def test_systemd_unit_renders_description_and_restart_sec():
    profile = copy.deepcopy(PROFILE)
    profile["systemd"]["description"] = "Worker runtime"
    profile["systemd"]["restart_sec"] = 7
    inv = LinodeInventory.model_validate(
        {
            "profiles": {"standard": profile},
            "nodes": [{"label": "worker-01", "profile": "standard"}],
        }
    )
    spec = inv.resolve_node("worker-01")
    bundle = render_node_bundle(spec)
    unit = bundle["systemd_unit"]
    assert "Description=Worker runtime" in unit
    assert "RestartSec=7" in unit
    script = render_apply_script(spec, ["unit:MemoryMax"])
    assert "Description=Worker runtime" in script
    assert "RestartSec=7" in script

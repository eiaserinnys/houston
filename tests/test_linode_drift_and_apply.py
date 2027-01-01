import copy
import json

import pytest
from fastapi.testclient import TestClient

from houston.app import create_app
from houston.core.auth import issue
from houston.core.config import HoustonConfig
from houston.providers.linode.drift import evaluate_drift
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
        "packages": ["git"],
        "swap_gb": 2,
        "ufw_allowed_ports": ["22/tcp", "4105/tcp"],
        "ipv6_unreachable_prefixes": ["2001:db8:10::/48"],
    },
    "systemd": {
        "service_name": "haniel.service",
        "working_dir": "/home/worker/runner",
        "exec_start": "/usr/bin/env runner",
        "cgroup": {"memory_max": "13.5G", "memory_swap_max": "2G"},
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
        "python_pth_file": "/home/worker/runner/.venv/lib/python3.11/site-packages/houston.pth",
        "python_pth_target": "/opt/houston/src",
        "python_packages": ["pyyaml"],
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
            }
        ],
        "crontabs": [
            {
                "user": "worker",
                "marker": "houston-sync",
                "line": "*/5 * * * * /home/worker/runner/sync.sh # houston-sync",
            }
        ],
        "runner_config_path": "/home/worker/runner/config.yaml",
        "required_runner_repos": ["houston"],
        "required_runner_services": ["haniel.service"],
    },
    "bindings": {
        "control_plane_url": "https://cp.example.com",
        "max_concurrent": 4,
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
    },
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
        {
            "label": "worker-02",
            "profile": "standard",
            "instance_id": 102,
            "host": "192.0.2.12",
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


class FakeLinodeAPI:
    def __init__(self, instances=None, types=None):
        self.instances = {i["id"]: i for i in instances or []}
        self.types = types or {"g6-standard-2": {"id": "g6-standard-2", "price": {"hourly": 0.1}}}
        self.deleted = []
        self.next_id = 9000

    async def list_instances(self):
        return [dict(v) for v in self.instances.values()]

    async def get_instance(self, id):
        return dict(self.instances[id]) if id in self.instances else None

    async def create_instance(self, payload):
        id = self.next_id
        self.next_id += 1
        inst = dict(payload, id=id, status="running", ipv4=["192.0.2.50"])
        self.instances[id] = inst
        return dict(inst)

    async def delete_instance(self, id):
        self.deleted.append(id)
        self.instances.pop(id, None)

    async def list_types(self):
        return list(self.types.values())

    async def get_type(self, id):
        return self.types.get(id)


class FakeTransport:
    def __init__(self, snapshots=None, fail_bootstrap=False):
        self.snapshots = snapshots or {}
        self.fail_bootstrap = fail_bootstrap
        self.calls = []

    async def run(self, node, script):
        self.calls.append((node.label, script))
        if "HOUSTON_SNAPSHOT_PY" in script:
            snap = self.snapshots.get(node.label)
            if isinstance(snap, list):
                snap = snap.pop(0) if len(snap) > 1 else snap[0]
            if isinstance(snap, Exception):
                raise snap
            return json.dumps(snap if snap is not None else {})
        if self.fail_bootstrap and "apt-get" in script:
            raise RuntimeError("bootstrap failed")
        return ""

    def scripts(self, label=None):
        return [s for l, s in self.calls if label is None or l == label]


class FakeRunPod:
    async def billing(self):
        return 100.0, 0.0

    async def list(self):
        return []

    async def get(self, id):
        return None

    async def delete_pod(self, id):
        pass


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
            "python_version": spec.runtimes.python_version or "",
            "node_version": spec.runtimes.node_version or "",
            "pnpm_version": spec.runtimes.pnpm_version or "",
            "binaries": {b: True for b in spec.runtimes.extra_binaries},
            "pth": {
                "exists": spec.runtimes.python_pth_file is not None,
                "content": spec.runtimes.python_pth_target or "",
            },
            "python_packages": {p: True for p in spec.runtimes.python_packages},
        },
        "env_keys": {
            path: list(keys)
            for path, keys in spec.services.required_env_keys.items()
        },
        "files": {
            f.path: {
                "exists": True,
                "kind": f.kind,
                "mode": f.mode or "644",
                "target": f.target,
            }
            for f in spec.services.required_files
        },
        "crontabs": {f"{c.user}:{c.marker}": True for c in spec.services.crontabs},
        "runner": {
            "config_exists": True,
            "repos": {r: True for r in spec.services.required_runner_repos},
            "services": {s: True for s in spec.services.required_runner_services},
        },
        "healthchecks": {
            "systemd_active": {u: True for u in spec.healthchecks.systemd_active},
            "http_local": {
                h.url: {"status": h.expect_status, "json": dict(h.expect_json)}
                for h in spec.healthchecks.http_local
            },
            "tcp_local": {t: True for t in spec.healthchecks.tcp_local},
        },
        "active_workload_detected": False,
    }
    for path, value in patch.items():
        set_path(snap, path.split("."), value)
    return snap


def set_path(data, path, value):
    cur = data
    for key in path[:-1]:
        cur = cur[key]
    cur[path[-1]] = value


@pytest.fixture
def harness(tmp_path):
    created = []
    counter = {"n": 0}

    def build(snapshots=None, instances=None, fail_bootstrap=False, inventory=None):
        counter["n"] += 1
        db_dir = tmp_path / f"case-{counter['n']}"
        db_dir.mkdir()
        api = FakeLinodeAPI(
            instances
            if instances is not None
            else [
                live_instance(101, "worker-01", "192.0.2.11"),
                live_instance(102, "worker-02", "192.0.2.12"),
            ]
        )
        transport = FakeTransport(snapshots=snapshots, fail_bootstrap=fail_bootstrap)
        config = HoustonConfig.model_validate(
            {
                "database": str(db_dir / "test.db"),
                "runpod": {
                    "template": {
                        "gpu": {"count": 1, "id": "base"},
                        "env": {"PUBLIC_KEY": "key-a"},
                    },
                    "hourly": 1,
                },
                "linode": {"inventory": inventory or INVENTORY},
            }
        )
        app = create_app(config, FakeRunPod(), linode_api=api, linode_transport=transport)
        client = TestClient(app)
        client.__enter__()
        created.append(client)
        client.api = api
        client.transport = transport
        client.tokens = {
            name: issue(app.state.pool.db, name, name)
            for name in ("admin", "worker")
        }

        def post(path, body, user="admin"):
            return client.post(
                path,
                json=body,
                headers={"Authorization": "Bearer " + client.tokens[user]},
            )

        client.post_json = post
        return client

    yield build
    for client in created:
        client.__exit__(None, None, None)


def test_drift_clean_and_skip_ssh(harness):
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    healthy = snapshot_for(spec)
    c = harness(snapshots={"worker-01": copy.deepcopy(healthy)})
    body = c.post_json("/v1/linode/drift", {"node": "worker-01"}, "worker").json()
    assert body["nodes"][0]["label"] == "worker-01"
    assert body["nodes"][0]["drifts"] == []
    assert body["nodes"][0]["ssh_checked"] is True
    assert c.transport.calls
    c.transport.calls.clear()
    body = c.post_json(
        "/v1/linode/drift", {"node": "worker-01", "skip_ssh": True}, "worker"
    ).json()
    assert body["nodes"][0]["drifts"] == []
    assert body["nodes"][0]["ssh_checked"] is False
    assert c.transport.calls == []


def test_drift_api_classification(harness):
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    c = harness(snapshots={"worker-01": snapshot_for(spec)})
    del c.api.instances[101]
    node = c.post_json("/v1/linode/drift", {"node": "worker-01"}, "worker").json()["nodes"][0]
    assert node["ssh_checked"] is False
    assert node["drifts"] == [
        {"field": "exists", "expected": True, "actual": False, "severity": "replace_required"}
    ]
    c.api.instances[101] = live_instance(101, "worker-01", "192.0.2.11", status="stopped")
    node = c.post_json("/v1/linode/drift", {"node": "worker-01"}, "worker").json()["nodes"][0]
    assert node["drifts"] == [
        {"field": "status", "expected": "running", "actual": "stopped", "severity": "restart_required"}
    ]
    c.api.instances[101] = live_instance(
        101,
        "worker-01",
        "192.0.2.11",
        region="us-west",
        type="g6-standard-8",
        tags=["other"],
        backups_enabled=True,
    )
    node = c.post_json("/v1/linode/drift", {"node": "worker-01"}, "worker").json()["nodes"][0]
    by_field = {d["field"]: d for d in node["drifts"]}
    assert set(by_field) == {"region", "type", "tags", "backups_enabled"}
    assert all(d["severity"] == "replace_required" for d in by_field.values())


def test_drift_ssh_classification(harness):
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    healthy = snapshot_for(spec)
    safe = copy.deepcopy(healthy)
    safe["tmpfiles"] = "d /wrong 0755 root root 1d\n"
    safe["crontabs"]["worker:houston-sync"] = False
    safe["ufw"] = {"active": False, "allowed": ["22/tcp"]}
    safe["ipv6_unreachable_routes"] = []
    safe["tmp_mount_masked"] = False
    safe["swap_gb"] = 0.0
    safe["ipv4_prefer_unit"]["content"] = "[Unit]\nstale\n"
    c = harness(snapshots={"worker-01": safe})
    node = c.post_json("/v1/linode/drift", {"node": "worker-01"}, "worker").json()["nodes"][0]
    by_field = {d["field"]: d for d in node["drifts"]}
    for field in [
        "tmpfiles",
        "crontab:houston-sync",
        "ufw_active",
        "ufw:4105/tcp",
        "ipv6_unreachable_route:2001:db8:10::/48",
        "tmp_mount_masked",
        "swap_gb",
        "ipv4_prefer_unit:ipv4-prefer.service",
    ]:
        assert by_field[field]["severity"] == "safe_online", field

    restart = copy.deepcopy(healthy)
    restart["systemd"]["unit"]["MemoryMax"] = "8G"
    restart["systemd"]["unit"]["TMPDIR"] = "/tmp"
    restart["systemd"]["oom_score_adjust"] = 0
    restart["systemd"]["drop_ins"]["30-memory-isolation.conf"] = (
        "[Service]\nMemoryMax=1G\n"
    )
    restart["systemd"]["delegate_controllers"] = "memory"
    restart["systemd"]["delegate_subgroup"] = "other"
    restart["systemd"]["main_cgroup"] = "/system.slice/haniel.service"
    restart["systemd"]["workload_memory_max"] = "8G"
    restart["systemd"]["env"]["WORKLOAD_MEMORY_MAX"] = "8G"
    restart["healthchecks"]["systemd_active"]["haniel.service"] = False
    restart["healthchecks"]["http_local"]["http://127.0.0.1:4105/health"] = {
        "status": 500,
        "json": {"ok": False},
    }
    restart["healthchecks"]["tcp_local"]["127.0.0.1:4105"] = False
    c = harness(snapshots={"worker-01": restart})
    node = c.post_json("/v1/linode/drift", {"node": "worker-01"}, "worker").json()["nodes"][0]
    by_field = {d["field"]: d for d in node["drifts"]}
    for field in [
        "unit:MemoryMax",
        "unit:TMPDIR",
        "oom_score_adjust",
        "drop_in:30-memory-isolation.conf",
        "delegate_controllers",
        "delegate_subgroup",
        "main_pid_cgroup",
        "workload_memory_max",
        "workload_memory_max_env",
        "health:systemd_active:haniel.service",
        "health:http:http://127.0.0.1:4105/health",
        "health:tcp:127.0.0.1:4105",
    ]:
        assert by_field[field]["severity"] == "restart_required", field

    replace = copy.deepcopy(healthy)
    replace["runtimes"]["python_version"] = "3.10.2"
    replace["runtimes"]["binaries"]["git"] = False
    replace["runtimes"]["pth"]["content"] = "/wrong"
    replace["runtimes"]["python_packages"]["pyyaml"] = False
    replace["env_keys"]["/home/worker/.config/houston/worker.env"] = ["CONTROL_PLANE_URL"]
    replace["files"]["/home/worker/runner/config.yaml"]["mode"] = "644"
    replace["runner"]["repos"]["houston"] = False
    c = harness(snapshots={"worker-01": replace})
    response = c.post_json(
        "/v1/linode/drift", {"node": "worker-01"}, "worker"
    ).json()
    by_field = {d["field"]: d for d in response["nodes"][0]["drifts"]}
    for field in [
        "runtime:python",
        "runtime:binary:git",
        "runtime:pth",
        "runtime:python_package:pyyaml",
        "env_key:/home/worker/.config/houston/worker.env:HOUSTON_TOKEN",
        "file:/home/worker/runner/config.yaml",
        "runner_repo:houston",
    ]:
        assert by_field[field]["severity"] == "replace_required", field
    assert "hunter2-secret" not in json.dumps(response)


def test_evaluate_drift_direct():
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    live = live_instance(101, "worker-01", "192.0.2.11")
    snapshot = snapshot_for(spec)
    assert evaluate_drift(spec, live, snapshot) == []
    snapshot["systemd"]["env"]["TMPDIR"] = "/tmp"
    snapshot["systemd"]["unit"]["TMPDIR"] = "/tmp"
    fields = {d["field"]: d for d in evaluate_drift(spec, live, snapshot)}
    assert fields["unit:TMPDIR"]["severity"] == "restart_required"


def test_apply_dry_run_and_audit(harness):
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    snap = snapshot_for(spec)
    snap["tmpfiles"] = "wrong\n"
    snap["ufw"] = {"active": False, "allowed": ["22/tcp"]}
    snap["crontabs"]["worker:houston-sync"] = False
    c = harness(snapshots={"worker-01": [copy.deepcopy(snap), copy.deepcopy(snap)]})
    body = c.post_json(
        "/v1/linode/apply",
        {"node": "worker-01", "dry_run": True, "reason": "audit dry"},
    ).json()
    assert body["dry_run"] is True
    node = body["nodes"][0]
    assert node["status"] == "planned"
    assert {"tmpfiles", "ufw_active", "ufw:4105/tcp", "crontab:houston-sync"} <= set(
        node["planned"]
    )
    assert node["applied"] == []
    assert not any("systemd-tmpfiles --create" in s for s in c.transport.scripts())
    audit = c.get(
        "/v1/audit?provider=linode&action=apply",
        headers={"Authorization": "Bearer " + c.tokens["admin"]},
    ).json()
    assert any(
        r["outcome"] == "dry_run" and r["reason"] == "audit dry" for r in audit
    )


def test_apply_rolling_sequential_and_fail_fast(harness):
    inv = LinodeInventory.model_validate(INVENTORY)
    bad = {}
    healthy = {}
    for label, id in [("worker-01", 101), ("worker-02", 102)]:
        spec = inv.resolve_node(label)
        bad[label] = snapshot_for(spec, tmpfiles="wrong\n")
        healthy[label] = snapshot_for(spec)
    c = harness(
        snapshots={
            "worker-01": [copy.deepcopy(bad["worker-01"]), copy.deepcopy(healthy["worker-01"])],
            "worker-02": [copy.deepcopy(bad["worker-02"]), copy.deepcopy(healthy["worker-02"])],
        }
    )
    body = c.post_json(
        "/v1/linode/apply", {"dry_run": False, "reason": "rolling"}
    ).json()
    assert [n["label"] for n in body["nodes"]] == ["worker-01", "worker-02"]
    assert all(n["status"] == "applied" for n in body["nodes"])
    assert all("tmpfiles" in n["applied"] for n in body["nodes"])
    script_labels = [label for label, _ in c.transport.calls]
    assert script_labels == [
        "worker-01",
        "worker-01",
        "worker-01",
        "worker-02",
        "worker-02",
        "worker-02",
    ]
    assert any("systemd-tmpfiles --create" in s for s in c.transport.scripts("worker-01"))
    audit = c.get(
        "/v1/audit?provider=linode&action=apply",
        headers={"Authorization": "Bearer " + c.tokens["admin"]},
    ).json()
    assert sum(1 for r in audit if r["outcome"] == "ok" and r["reason"] == "rolling") == 2

    unhealthy = copy.deepcopy(healthy["worker-01"])
    unhealthy["healthchecks"]["systemd_active"]["haniel.service"] = False
    c2 = harness(
        snapshots={
            "worker-01": [copy.deepcopy(bad["worker-01"]), unhealthy],
            "worker-02": [copy.deepcopy(bad["worker-02"]), copy.deepcopy(healthy["worker-02"])],
        }
    )
    body = c2.post_json(
        "/v1/linode/apply", {"dry_run": False, "reason": "ff", "fail_fast": True}
    ).json()
    assert body["stopped_early"] is True
    assert body["remaining"] == ["worker-02"]
    assert [n["label"] for n in body["nodes"]] == ["worker-01"]
    assert body["nodes"][0]["status"] == "failed"
    assert body["nodes"][0]["health_failures"]
    assert not any(label == "worker-02" for label, _ in c2.transport.calls)
    audit = c2.get(
        "/v1/audit?provider=linode&action=apply",
        headers={"Authorization": "Bearer " + c2.tokens["admin"]},
    ).json()
    assert any(r["outcome"] == "failed" and r["resource_id"] == "worker-01" for r in audit)


def test_drift_and_apply_skip_ssh_disabled_nodes(harness):
    inventory = {
        "profiles": {"standard": PROFILE},
        "nodes": [
            {
                "label": "worker-01",
                "profile": "standard",
                "instance_id": 101,
                "host": "192.0.2.11",
            },
            {
                "label": "persistent-01",
                "profile": "standard",
                "role": "persistent",
                "instance_id": 200,
                "host": "192.0.2.20",
            },
            {
                "label": "nossh-01",
                "profile": "standard",
                "ssh_enabled": False,
                "instance_id": 201,
                "host": "192.0.2.21",
            },
            {
                "label": "persistent-ssh-01",
                "profile": "standard",
                "role": "persistent",
                "ssh_enabled": True,
                "instance_id": 202,
                "host": "192.0.2.22",
            },
        ],
    }
    inv = LinodeInventory.model_validate(inventory)
    snapshots = {
        label: snapshot_for(inv.resolve_node(label))
        for label in ("worker-01", "persistent-ssh-01")
    }
    instances = [
        live_instance(101, "worker-01", "192.0.2.11"),
        live_instance(200, "persistent-01", "192.0.2.20"),
        live_instance(201, "nossh-01", "192.0.2.21"),
        live_instance(202, "persistent-ssh-01", "192.0.2.22"),
    ]
    c = harness(snapshots=snapshots, instances=instances, inventory=inventory)
    body = c.post_json("/v1/linode/drift", {}, "worker").json()
    nodes = {n["label"]: n for n in body["nodes"]}
    assert nodes["worker-01"]["ssh_checked"] is True
    assert nodes["persistent-ssh-01"]["ssh_checked"] is True
    assert nodes["persistent-01"]["ssh_checked"] is False
    assert nodes["nossh-01"]["ssh_checked"] is False
    assert {label for label, _ in c.transport.calls} == {
        "worker-01",
        "persistent-ssh-01",
    }

    c.api.instances[200] = live_instance(
        200, "persistent-01", "192.0.2.20", region="us-west"
    )
    c.transport.calls.clear()
    node = c.post_json(
        "/v1/linode/drift", {"node": "persistent-01"}, "worker"
    ).json()["nodes"][0]
    assert node["ssh_checked"] is False
    assert [d["field"] for d in node["drifts"]] == ["region"]
    assert c.transport.calls == []

    c.api.instances[200] = live_instance(200, "persistent-01", "192.0.2.20")
    c.transport.calls.clear()
    dry = c.post_json(
        "/v1/linode/apply",
        {"node": "persistent-01", "dry_run": True, "reason": "skip"},
        "admin",
    ).json()
    assert dry["nodes"][0]["status"] == "skipped_ssh_disabled"
    assert c.transport.calls == []

    applied = c.post_json(
        "/v1/linode/apply",
        {
            "node": "nossh-01",
            "dry_run": False,
            "reason": "skip",
            "allow_restart": True,
            "force": True,
        },
        "admin",
    ).json()
    node = applied["nodes"][0]
    assert node["status"] == "skipped_ssh_disabled"
    assert node["applied"] == []
    assert c.transport.calls == []
    events = c.get(
        "/v1/audit?provider=linode&action=apply",
        headers={"Authorization": "Bearer " + c.tokens["admin"]},
    ).json()
    assert any(r["outcome"] == "skipped_ssh_disabled" for r in events)


def test_apply_restart_hold_and_force(harness):
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    drifted = snapshot_for(spec, **{"systemd.unit.MemoryMax": "8G"})
    drifted["active_workload_detected"] = True
    healthy = snapshot_for(spec)
    c = harness(snapshots={"worker-01": [copy.deepcopy(drifted), copy.deepcopy(healthy)]})
    body = c.post_json(
        "/v1/linode/apply",
        {
            "node": "worker-01",
            "dry_run": False,
            "reason": "hold busy",
            "allow_restart": True,
        },
    ).json()
    node = body["nodes"][0]
    assert node["status"] == "skipped_busy"
    assert node["active_workload_detected"] is True
    assert any(
        s["field"] == "unit:MemoryMax" and s["reason"] == "skipped_busy"
        for s in node["skipped"]
    )
    assert not any("systemctl restart" in s for s in c.transport.scripts())
    audit = c.get(
        "/v1/audit?provider=linode&action=apply",
        headers={"Authorization": "Bearer " + c.tokens["admin"]},
    ).json()
    assert any(r["outcome"] == "skipped_busy" for r in audit)

    c2 = harness(snapshots={"worker-01": [copy.deepcopy(drifted), copy.deepcopy(healthy)]})
    body = c2.post_json(
        "/v1/linode/apply",
        {
            "node": "worker-01",
            "dry_run": False,
            "reason": "force",
            "allow_restart": True,
            "force": True,
        },
    ).json()
    node = body["nodes"][0]
    assert node["status"] == "applied"
    assert "unit:MemoryMax" in node["applied"]
    assert any("systemctl restart haniel.service" in s for s in c2.transport.scripts())

    idle = copy.deepcopy(drifted)
    idle["active_workload_detected"] = False
    c3 = harness(snapshots={"worker-01": [copy.deepcopy(idle)]})
    body = c3.post_json(
        "/v1/linode/apply",
        {"node": "worker-01", "dry_run": False, "reason": "no restart"},
    ).json()
    node = body["nodes"][0]
    assert node["status"] == "applied"
    assert any(
        s["field"] == "unit:MemoryMax" and s["reason"] == "restart_not_allowed"
        for s in node["skipped"]
    )
    assert not any("systemctl restart" in s for s in c3.transport.scripts())


def test_dropin_drift_is_not_written_without_restart(harness):
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    drifted = snapshot_for(spec)
    drifted["systemd"]["drop_ins"]["30-memory-isolation.conf"] = (
        "[Service]\nOOMPolicy=continue\n"
    )
    healthy = snapshot_for(spec)
    c = harness(snapshots={"worker-01": [copy.deepcopy(drifted), copy.deepcopy(healthy)]})
    body = c.post_json(
        "/v1/linode/apply",
        {"node": "worker-01", "dry_run": False, "reason": "dropin only"},
    ).json()
    node = body["nodes"][0]
    assert node["status"] == "applied"
    assert any(
        s["field"] == "drop_in:30-memory-isolation.conf"
        and s["reason"] == "restart_not_allowed"
        for s in node["skipped"]
    )
    assert not any(".d/30-memory-isolation.conf" in s for s in c.transport.scripts())
    assert not any("systemctl restart" in s for s in c.transport.scripts())

    c2 = harness(snapshots={"worker-01": [copy.deepcopy(drifted), copy.deepcopy(healthy)]})
    body = c2.post_json(
        "/v1/linode/apply",
        {
            "node": "worker-01",
            "dry_run": False,
            "reason": "dropin restart",
            "allow_restart": True,
        },
    ).json()
    node = body["nodes"][0]
    assert "drop_in:30-memory-isolation.conf" in node["applied"]
    scripts = c2.transport.scripts("worker-01")
    rewrites = [s for s in scripts if "systemctl restart haniel.service" in s]
    assert len(rewrites) == 1
    assert "HOUSTON_UNIT" in rewrites[0]
    assert ".d/30-memory-isolation.conf" in rewrites[0]


def test_apply_restart_recovers_and_continues(harness):
    inv = LinodeInventory.model_validate(INVENTORY)
    spec = inv.resolve_node("worker-01")
    drifted = snapshot_for(spec, **{"systemd.unit.MemoryMax": "8G"})
    starting = snapshot_for(spec, **{"healthchecks.tcp_local": {}})
    c = harness(snapshots={
        spec.label: [drifted, starting, snapshot_for(spec)],
        "worker-02": snapshot_for(inv.resolve_node("worker-02")),
    })
    c.app.state.linode.apply_health_timeout = 0.1
    c.app.state.linode.poll_interval = 0.001
    body = c.post_json(
        "/v1/linode/apply", {"dry_run": False, "allow_restart": True, "reason": "rolling"}
    ).json()
    assert body["nodes"][0]["status"] == "applied"
    assert body["nodes"][0]["health_failures"] == []
    assert body["nodes"][1]["label"] == "worker-02"


def test_apply_restart_timeout_reports_last_failures(harness):
    spec = LinodeInventory.model_validate(INVENTORY).resolve_node("worker-01")
    drifted = snapshot_for(spec, **{"systemd.unit.MemoryMax": "8G"})
    starting = snapshot_for(spec, **{"healthchecks.http_local": {}})
    failed = snapshot_for(spec, **{"healthchecks.tcp_local": {}})
    c = harness(snapshots={spec.label: [drifted, starting, failed]})
    c.app.state.linode.apply_health_timeout = 0.02
    c.app.state.linode.poll_interval = 0.001
    body = c.post_json(
        "/v1/linode/apply", {"dry_run": False, "allow_restart": True, "reason": "timeout"}
    ).json()
    node = body["nodes"][0]
    assert node["status"] == "failed"
    assert node["health_failures"] == [f"health:tcp:{spec.healthchecks.tcp_local[0]}"]
    assert body["remaining"] == ["worker-02"]

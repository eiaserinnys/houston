import json
import re

import pytest
from fastapi.testclient import TestClient

from houston.app import create_app
from houston.core.auth import issue
from houston.core.config import HoustonConfig, LinodeAutoscalingConfig
from houston.providers.linode.autoscaler import (
    FleetNode,
    FleetSnapshot,
    ScaleDemand,
    ThresholdScalePolicy,
)
from houston.providers.linode.transport import TransportError

PROFILE = {
    "instance": {
        "region": "us-east",
        "type": "g6-standard-2",
        "image": "linode/debian12",
        "tags": ["worker"],
        "hourly_usd": 0.1,
    },
    "os": {"user": "worker", "group": "worker", "packages": ["git"]},
    "systemd": {"service_name": "haniel.service"},
    "bindings": {"control_plane_url": "https://cp.example.com", "max_concurrent": 4},
}

EXPENSIVE = {
    "instance": {
        "region": "us-east",
        "type": "g6-highmem-1",
        "image": "linode/debian12",
        "tags": ["worker"],
        "hourly_usd": 0.5,
    },
    "systemd": {"service_name": "haniel.service"},
}

INVENTORY = {
    "profiles": {"standard": PROFILE, "expensive": EXPENSIVE},
    "nodes": [
        {"label": "worker-01", "profile": "standard"},
        {
            "label": "worker-02",
            "profile": "standard",
            "instance_id": 401,
            "host": "192.0.2.41",
        },
        {
            "label": "persistent-01",
            "profile": "standard",
            "role": "persistent",
            "protected": True,
            "instance_id": 200,
            "host": "192.0.2.20",
        },
        {"label": "tagged-01", "profile": "standard"},
        {
            "label": "id-01",
            "profile": "standard",
            "instance_id": 301,
            "host": "192.0.2.31",
        },
        {"label": "label-01", "profile": "standard"},
        {
            "label": "protected-01",
            "profile": "standard",
            "protected": True,
            "instance_id": 303,
            "host": "192.0.2.33",
        },
        {"label": "expensive-01", "profile": "expensive"},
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


def default_instances():
    return [
        live_instance(200, "persistent-01", "192.0.2.20", tags=["persistent"]),
        live_instance(201, "tagged-01", "192.0.2.21", tags=["protected"]),
        live_instance(301, "id-01", "192.0.2.31"),
        live_instance(302, "label-01", "192.0.2.32"),
        live_instance(303, "protected-01", "192.0.2.33"),
        live_instance(401, "worker-02", "192.0.2.41"),
    ]


class FakeLinodeAPI:
    def __init__(self, instances=None, types=None):
        self.instances = {i["id"]: i for i in instances or default_instances()}
        self.types = types or {
            "g6-standard-2": {"id": "g6-standard-2", "price": {"hourly": 0.1}},
            "g6-highmem-1": {"id": "g6-highmem-1", "price": {"hourly": 0.5}},
        }
        self.created = []
        self.deleted = []
        self.next_id = 9000
        self.create_error = None

    async def list_instances(self):
        return [dict(v) for v in self.instances.values()]

    async def get_instance(self, id):
        return dict(self.instances[id]) if id in self.instances else None

    async def create_instance(self, payload):
        if self.create_error:
            raise self.create_error
        id = self.next_id
        self.next_id += 1
        inst = dict(payload, id=id, status="running", ipv4=["192.0.2.50"])
        self.instances[id] = inst
        self.created.append(payload)
        return dict(inst)

    async def delete_instance(self, id):
        self.deleted.append(id)
        self.instances.pop(id, None)

    async def list_types(self):
        return list(self.types.values())

    async def get_type(self, id):
        return self.types.get(id)


class FakeTransport:
    def __init__(self, snapshots=None, fail_on=None):
        self.snapshots = snapshots or {}
        self.fail_on = fail_on
        self.calls = []

    async def run(self, node, script):
        self.calls.append((node.label, script))
        if "HOUSTON_SNAPSHOT_PY" in script:
            snap = self.snapshots.get(node.label, {})
            if callable(snap):
                snap = snap()
            return json.dumps(snap)
        if self.fail_on and self.fail_on in script:
            raise TransportError("ssh failed")
        return ""


class FakeRunPod:
    async def billing(self):
        return 100.0, 0.0

    async def list(self):
        return []

    async def get(self, id):
        return None

    async def delete_pod(self, id):
        pass


@pytest.fixture
def build(tmp_path):
    created = []
    counter = {"n": 0}

    def make(
        *,
        guardrails=None,
        autoscaling=None,
        inventory=None,
        linode=True,
        transport_kwargs=None,
    ):
        counter["n"] += 1
        db_dir = tmp_path / f"case-{counter['n']}"
        db_dir.mkdir()
        api = FakeLinodeAPI()
        transport = FakeTransport(**(transport_kwargs or {}))
        config = {
            "database": str(db_dir / "test.db"),
            "runpod": {
                "template": {
                    "gpu": {"count": 1, "id": "base"},
                    "env": {"PUBLIC_KEY": "key-a"},
                },
                "hourly": 1,
            },
        }
        if linode:
            config["linode"] = {"inventory": inventory or INVENTORY}
            if guardrails is not None:
                config["linode"]["guardrails"] = guardrails
            if autoscaling is not None:
                config["linode"]["autoscaling"] = autoscaling
        app = create_app(
            HoustonConfig.model_validate(config),
            FakeRunPod(),
            linode_api=api if linode else None,
            linode_transport=transport,
        )
        client = TestClient(app)
        client.__enter__()
        created.append(client)
        client.api = api
        client.transport = transport
        client.tokens = {
            name: issue(app.state.pool.db, name, name) for name in ("admin", "worker")
        }

        def call(method, path, body=None, user="admin", key=None):
            headers = {"Authorization": "Bearer " + client.tokens[user]}
            if key:
                headers["Idempotency-Key"] = key
            if method == "get":
                return client.get(path, headers=headers)
            return client.post(path, json=body or {}, headers=headers)

        client.call = call
        return client

    yield make
    for client in created:
        client.__exit__(None, None, None)


def audit(client, **query):
    qs = "&".join(f"{k}={v}" for k, v in query.items())
    response = client.call("get", "/v1/audit?provider=linode&" + qs)
    return response.json()


def test_status_standby_and_permissions(build):
    c = build(linode=False)
    status = c.call("get", "/v1/linode/status").json()
    assert status["phase"] == 2 and status["configured"] is False
    assert status["spend"] is None and status["status"] == "standby"
    assert "linode" in c.call("get", "/v1/providers").json()
    assert (
        c.call("post", "/v1/linode/nodes/provision", {"label": "worker-01"}).status_code
        == 503
    )

    c = build()
    worker_calls = [
        ("/v1/linode/apply", {"reason": "x"}),
        ("/v1/linode/nodes/provision", {"label": "worker-01", "dry_run": True}),
        ("/v1/linode/nodes/worker-02/replace", {"dry_run": True}),
        ("/v1/linode/nodes/worker-02/delete", {"reason": "x"}),
        ("/v1/linode/scale/execute", {"demand": {"queued": 0}}),
    ]
    for path, body in worker_calls:
        response = c.call("post", path, body, user="worker")
        assert response.status_code == 403, path
    assert (
        c.call(
            "post", "/v1/linode/nodes/provision", {"label": "worker-01", "dry_run": True}
        ).status_code
        == 200
    )
    assert (
        c.call(
            "post", "/v1/linode/apply", {"dry_run": True, "reason": "check"}
        ).status_code
        == 200
    )
    assert (
        c.call("post", "/v1/linode/scale/execute", {"demand": {"queued": 0}}).status_code
        == 200
    )
    deleted = c.call(
        "post", "/v1/linode/nodes/worker-02/delete", {"reason": "done"}
    )
    assert deleted.status_code == 200
    assert c.api.deleted == [401]
    ok = audit(c, action="delete")
    assert any(r["outcome"] == "ok" and r["reason"] == "admin_force" for r in ok)


def test_provision_dry_run_success_idempotency(build):
    c = build()
    dry = c.call(
        "post", "/v1/linode/nodes/provision", {"label": "worker-01", "dry_run": True}
    ).json()
    assert dry["dry_run"] is True and dry["label"] == "worker-01"
    assert dry["hourly_usd"] == 0.1
    assert dry["guardrails"]["projected_nodes"] == 7
    assert c.api.created == [] and c.transport.calls == []

    body = {"label": "worker-01", "dry_run": False, "reason": "first"}
    first = c.call("post", "/v1/linode/nodes/provision", body, key="k1")
    assert first.status_code == 200
    result = first.json()
    assert result["provisioned"] is True
    assert result["instance_id"] == 9000 and result["host"] == "192.0.2.50"
    assert len(c.api.created) == 1
    payload = c.api.created[0]
    assert payload["label"] == "worker-01"
    assert payload["region"] == "us-east" and payload["type"] == "g6-standard-2"
    assert payload["tags"] == ["worker"] and payload["backups_enabled"] is False
    assert "authorized_keys" not in payload
    assert any("apt-get install" in script for _, script in c.transport.calls)
    replay = c.call("post", "/v1/linode/nodes/provision", body, key="k1")
    assert replay.status_code == 200 and replay.json() == result
    assert len(c.api.created) == 1
    assert (
        c.call(
            "post",
            "/v1/linode/nodes/provision",
            body | {"reason": "other"},
            key="k1",
        ).status_code
        == 409
    )
    assert (
        c.call(
            "post", "/v1/linode/nodes/provision", body, key="k2"
        ).json()["detail"]
        == "stored_node"
    )
    nodes = c.call("get", "/v1/linode/nodes", user="worker").json()["nodes"]
    node = next(n for n in nodes if n["label"] == "worker-01")
    assert node["state"] == "active" and node["instance_id"] == 9000
    assert node["host"] == "192.0.2.50"
    events = audit(c, action="create")
    assert any(r["outcome"] == "ok" and r["reason"] == "first" for r in events)


def test_provision_failure_rollback(build):
    c = build(transport_kwargs={"fail_on": "apt-get"})
    body = {"label": "worker-01", "dry_run": False, "reason": "fail"}
    response = c.call("post", "/v1/linode/nodes/provision", body, key="fail")
    assert response.status_code == 502
    detail = response.json()
    assert detail["detail"] == "provision_failed"
    assert detail["stage"] == "bootstrap" and detail["rolled_back"] is True
    assert c.api.deleted == [9000]
    assert 9000 not in c.api.instances
    events = audit(c, action="delete")
    assert any(r["reason"] == "create_rollback" and r["outcome"] == "ok" for r in events)
    c.transport.fail_on = None
    retried = c.call("post", "/v1/linode/nodes/provision", body, key="fail")
    assert retried.status_code == 200 and retried.json()["provisioned"] is True
    assert retried.json()["instance_id"] == 9001
    c2 = build(transport_kwargs={"fail_on": "apt-get"})
    response = c2.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "worker-01", "dry_run": False, "rollback_on_failure": False},
        key="keep",
    )
    assert response.status_code == 502
    assert response.json()["rolled_back"] is False
    assert c2.api.deleted == [] and len(c2.api.instances) == 7


def test_provision_generates_root_pass_without_leaking(build):
    c = build()
    first = c.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "worker-01", "dry_run": False, "reason": "pass"},
        key="pass-1",
    )
    assert first.status_code == 200
    second = c.call(
        "post",
        "/v1/linode/nodes/provision",
        {
            "label": "extra-01",
            "profile": "standard",
            "dry_run": False,
            "reason": "pass",
        },
        key="pass-2",
    )
    assert second.status_code == 200
    assert len(c.api.created) == 2
    passwords = [payload.get("root_pass") for payload in c.api.created]
    for password in passwords:
        assert isinstance(password, str)
        assert len(password) >= 16
        assert re.search(r"[A-Z]", password)
        assert re.search(r"[a-z]", password)
        assert re.search(r"[0-9]", password)
        assert re.search(r"[^A-Za-z0-9]", password)
    assert passwords[0] != passwords[1]
    exposed = [
        first.text,
        second.text,
        c.call("get", "/v1/linode/nodes", user="worker").text,
        c.call("get", "/v1/audit", user="worker").text,
    ]
    db = c.app.state.linode.db
    for table in ("linode_nodes", "operations", "audit_events"):
        rows = db.execute(f"select * from {table}").fetchall()
        exposed.append(json.dumps([dict(r) for r in rows], default=str))
    for password in passwords:
        assert all(password not in text for text in exposed)


def test_provision_ssh_wait_timeout_uses_ssh_wait_stage(build):
    c = build(transport_kwargs={"fail_on": "true"})
    c.app.state.linode.ssh_timeout = 0
    response = c.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "worker-01", "dry_run": False, "reason": "ssh"},
        key="ssh-wait",
    )
    assert response.status_code == 502
    detail = response.json()
    assert detail["detail"] == "provision_failed"
    assert detail["stage"] == "ssh_wait"
    assert detail["rolled_back"] is True
    events = audit(c, action="create")
    assert any(
        r["outcome"] == "failed" and r["reason"] == "ssh_wait" for r in events
    )


def test_provision_health_verifies_v6_routes(build):
    profile = {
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
            "ipv6_unreachable_prefixes": ["2001:db8:10::/48"],
        },
        "systemd": {"service_name": "haniel.service"},
    }
    inventory = {
        "profiles": {"standard": profile},
        "nodes": [{"label": "worker-01", "profile": "standard"}],
    }
    missing = build(
        inventory=inventory,
        transport_kwargs={
            "snapshots": {"worker-01": {"ipv6_unreachable_routes": []}}
        },
    )
    response = missing.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "worker-01", "dry_run": False, "reason": "routes"},
        key="routes-bad",
    )
    assert response.status_code == 502
    assert response.json()["stage"] == "health"
    assert missing.api.deleted == [9000]

    present = build(
        inventory=inventory,
        transport_kwargs={
            "snapshots": {
                "worker-01": {"ipv6_unreachable_routes": ["2001:db8:10::/48"]}
            }
        },
    )
    response = present.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "worker-01", "dry_run": False, "reason": "routes"},
        key="routes-ok",
    )
    assert response.status_code == 200
    assert response.json()["provisioned"] is True

    health_profile = json.loads(json.dumps(profile))
    health_profile["os"].pop("ipv6_unreachable_prefixes")
    health_profile["healthchecks"] = {
        "routes_v6_unreachable": ["2001:db8:30::/48"]
    }
    health_inventory = {
        "profiles": {"standard": health_profile},
        "nodes": [{"label": "worker-01", "profile": "standard"}],
    }
    bad_health = build(
        inventory=health_inventory,
        transport_kwargs={
            "snapshots": {"worker-01": {"ipv6_unreachable_routes": []}}
        },
    )
    response = bad_health.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "worker-01", "dry_run": False, "reason": "routes"},
        key="routes-health-bad",
    )
    assert response.status_code == 502
    assert response.json()["stage"] == "health"


def test_delete_protection_and_replace_protection(build):
    c = build(guardrails={"protected_ids": [301], "protected_labels": ["label-01"]})
    expected_reasons = {
        "persistent-01": "persistent_role",
        "tagged-01": "protected_tag:protected",
        "id-01": "protected_id",
        "label-01": "protected_label",
        "protected-01": "protected_flag",
    }
    for label, reason in expected_reasons.items():
        response = c.call(
            "post", f"/v1/linode/nodes/{label}/delete", {"reason": "try"}
        )
        assert response.status_code == 403, label
        body = response.json()
        assert body["detail"] == "protected_node"
        assert reason in body["reasons"], (label, body["reasons"])
    c.api.deleted.clear()
    for label in expected_reasons:
        response = c.call(
            "post", f"/v1/linode/nodes/{label}/replace", {"dry_run": True}
        )
        assert response.status_code == 403, label
        assert response.json()["detail"] == "protected_node"
    assert c.api.deleted == []
    events = audit(c, action="delete")
    denied = [r for r in events if r["outcome"] == "denied" and r["reason"] == "protected_node"]
    assert {r["resource_id"] for r in denied} == set(expected_reasons)
    assert all(r["actor"] == "admin" for r in denied)


def test_replace_surge_drain_and_success(build):
    c = build(guardrails={"max_nodes": 7})
    provision = c.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "worker-01", "dry_run": False},
        key="p1",
    )
    assert provision.status_code == 200
    surge = c.call(
        "post", "/v1/linode/nodes/worker-01/replace", {"dry_run": True}
    )
    assert surge.status_code == 409 and surge.json()["detail"] == "max_nodes"
    assert len(c.api.created) == 1

    c2 = build()
    provision = c2.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "worker-01", "dry_run": False},
        key="p1",
    ).json()
    old_id = provision["instance_id"]
    c2.transport.snapshots["worker-01"] = {"active_workload_detected": True}
    drain = c2.call(
        "post",
        "/v1/linode/nodes/worker-01/replace",
        {"new_label": "worker-01-new", "dry_run": False, "force_drain": False},
        key="r1",
    )
    assert drain.status_code == 200
    body = drain.json()
    assert body["replaced"] is False and body["status"] == "drain_pending"
    assert body["old_instance_id"] == old_id
    assert c2.api.deleted == []
    assert old_id in c2.api.instances and body["new_instance_id"] in c2.api.instances
    nodes = {
        n["label"]: n for n in c2.call("get", "/v1/linode/nodes").json()["nodes"]
    }
    assert nodes["worker-01"]["state"] == "active"
    assert nodes["worker-01-new"]["state"] == "active"
    replay = c2.call(
        "post",
        "/v1/linode/nodes/worker-01/replace",
        {"new_label": "worker-01-new", "dry_run": False, "force_drain": False},
        key="r1",
    )
    assert replay.json() == body and len(c2.api.created) == 2

    c3 = build()
    provision = c3.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "worker-01", "dry_run": False},
        key="p1",
    ).json()
    collision = c3.call(
        "post",
        "/v1/linode/nodes/worker-01/replace",
        {"new_label": "worker-01", "dry_run": False},
    )
    assert collision.status_code == 409 and collision.json()["detail"] == "stored_node"
    c3.transport.snapshots["worker-01"] = {"active_workload_detected": True}
    forced = c3.call(
        "post",
        "/v1/linode/nodes/worker-01/replace",
        {"new_label": "worker-01-new", "dry_run": False, "force_drain": True},
        key="r2",
    )
    assert forced.status_code == 200 and forced.json()["replaced"] is True
    assert c3.api.deleted == [provision["instance_id"]]
    assert provision["instance_id"] not in c3.api.instances
    events = audit(c3, action="delete")
    assert any(r["reason"] == "node_replaced" and r["outcome"] == "ok" for r in events)
    replace_events = audit(c3, action="replace")
    assert any(r["outcome"] == "ok" for r in replace_events)
    nodes = {
        n["label"]: n for n in c3.call("get", "/v1/linode/nodes").json()["nodes"]
    }
    assert nodes["worker-01"]["state"] == "deleted"
    assert nodes["worker-01-new"]["state"] == "active"


def test_guardrail_limits(build):
    c = build(guardrails={"max_nodes": 6})
    response = c.call(
        "post", "/v1/linode/nodes/provision", {"label": "worker-01", "dry_run": True}
    )
    assert response.status_code == 409 and response.json()["detail"] == "max_nodes"
    assert any(
        r["outcome"] == "denied" and r["reason"] == "max_nodes"
        for r in audit(c, action="create")
    )

    c = build(guardrails={"max_managed_nodes": 1})
    assert (
        c.call(
            "post",
            "/v1/linode/nodes/provision",
            {"label": "worker-01", "dry_run": False},
            key="a",
        ).status_code
        == 200
    )
    response = c.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "extra-01", "profile": "standard", "dry_run": True},
    )
    assert (
        response.status_code == 409
        and response.json()["detail"] == "max_managed_nodes"
    )

    c = build()
    response = c.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "expensive-01", "dry_run": True},
    )
    assert (
        response.status_code == 429
        and response.json()["detail"] == "per_node_hourly_limit"
    )

    c = build(guardrails={"hourly_limit": 0.5})
    response = c.call(
        "post", "/v1/linode/nodes/provision", {"label": "worker-01", "dry_run": True}
    )
    assert (
        response.status_code == 429 and response.json()["detail"] == "hourly_limit"
    )

    c = build(guardrails={"create_rate_10m": 1})
    assert (
        c.call(
            "post",
            "/v1/linode/nodes/provision",
            {"label": "worker-01", "dry_run": False},
            key="a",
        ).status_code
        == 200
    )
    response = c.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "extra-01", "profile": "standard", "dry_run": True},
    )
    assert (
        response.status_code == 429
        and response.json()["detail"] == "create_rate_10m"
    )

    c = build(guardrails={"create_rate_10m": 10, "create_rate_1h": 1})
    assert (
        c.call(
            "post",
            "/v1/linode/nodes/provision",
            {"label": "worker-01", "dry_run": False},
            key="a",
        ).status_code
        == 200
    )
    response = c.call(
        "post",
        "/v1/linode/nodes/provision",
        {"label": "extra-01", "profile": "standard", "dry_run": True},
    )
    assert (
        response.status_code == 429
        and response.json()["detail"] == "create_rate_1h"
    )


def test_autoscaler_policy_and_execution(build):
    policy_config = LinodeAutoscalingConfig(
        enabled=True,
        max_ephemeral_nodes=1,
        idle_reclaim_minutes=30,
        scale_up_queue_threshold=4,
        default_ephemeral_profile="standard",
    )
    policy = ThresholdScalePolicy(policy_config)
    now = 10000.0
    old = now - 31 * 60
    fleet = FleetSnapshot(
        nodes=[
            FleetNode(label="ep-1", lifecycle="ephemeral", role="ephemeral", idle_since=old),
            FleetNode(label="static-1", lifecycle="static", idle_since=old),
            FleetNode(
                label="persist-1",
                lifecycle="static",
                role="persistent",
                protected=True,
                idle_since=old,
            ),
            FleetNode(
                label="ep-prot",
                lifecycle="ephemeral",
                role="ephemeral",
                protected=True,
                idle_since=old,
            ),
            FleetNode(
                label="ep-busy",
                lifecycle="ephemeral",
                role="ephemeral",
                active_sessions=2,
                idle_since=old,
            ),
            FleetNode(
                label="ep-new",
                lifecycle="ephemeral",
                role="ephemeral",
                idle_since=now - 60,
            ),
        ]
    )
    decision = policy.evaluate(ScaleDemand(), fleet, now)
    assert decision.reclaim == ["ep-1"] and decision.scale_up == 0
    static_fleet = FleetSnapshot(nodes=[FleetNode(label="static-1")])
    up = policy.evaluate(ScaleDemand(queued=4), static_fleet, now)
    assert up.scale_up == 1 and up.profile == "standard"
    assert policy.evaluate(ScaleDemand(queued=3), static_fleet, now).scale_up == 0
    disabled = ThresholdScalePolicy(LinodeAutoscalingConfig())
    off = disabled.evaluate(ScaleDemand(queued=10), static_fleet, now)
    assert off.scale_up == 0 and off.reclaim == [] and off.reason == "disabled"
    zero = ThresholdScalePolicy(
        LinodeAutoscalingConfig(
            enabled=True,
            default_ephemeral_profile="standard",
            scale_up_queue_threshold=1,
            max_ephemeral_nodes=0,
        )
    )
    assert zero.evaluate(ScaleDemand(queued=10), static_fleet, now).scale_up == 0

    c = build(autoscaling=policy_config.model_dump())
    evaluated = c.call(
        "post", "/v1/linode/scale/evaluate", {"demand": {"queued": 4}}, user="worker"
    ).json()
    assert evaluated["scale_up"] == 1 and evaluated["profile"] == "standard"
    evaluated = c.call(
        "post",
        "/v1/linode/scale/evaluate",
        {
            "demand": {"queued": 4},
            "nodes": [
                {
                    "label": "ep-1",
                    "lifecycle": "ephemeral",
                    "role": "ephemeral",
                    "active_sessions": 0,
                    "idle_since": 1,
                }
            ],
        },
        user="worker",
    ).json()
    assert evaluated["scale_up"] == 0 and evaluated["reclaim"] == ["ep-1"]

    executed = c.call(
        "post",
        "/v1/linode/scale/execute",
        {"demand": {"queued": 4}, "reason": "queue", "dry_run": False},
    )
    assert executed.status_code == 200
    body = executed.json()
    assert body["decision"]["scale_up"] == 1 and len(body["scale_up"]) == 1
    created = body["scale_up"][0]
    assert created["provisioned"] is True
    assert len(c.api.created) == 1
    ephemeral_label = created["label"]
    row = c.call("get", "/v1/linode/nodes").json()["nodes"]
    row = next(n for n in row if n["label"] == ephemeral_label)
    assert row["lifecycle"] == "ephemeral" and row["state"] == "active"
    assert any(
        r["action"] == "scale_up" and r["outcome"] == "ok"
        for r in audit(c)
    )

    reclaimed = c.call(
        "post",
        "/v1/linode/scale/execute",
        {
            "demand": {"queued": 0},
            "nodes": [
                {
                    "label": ephemeral_label,
                    "lifecycle": "ephemeral",
                    "role": "ephemeral",
                    "active_sessions": 0,
                    "idle_since": 1,
                },
                {
                    "label": "worker-02",
                    "lifecycle": "static",
                    "role": "worker",
                    "active_sessions": 0,
                    "idle_since": 1,
                },
                {
                    "label": "persistent-01",
                    "lifecycle": "static",
                    "role": "persistent",
                    "protected": True,
                    "active_sessions": 0,
                    "idle_since": 1,
                },
            ],
            "reason": "idle",
            "dry_run": False,
        },
    )
    assert reclaimed.status_code == 200
    body = reclaimed.json()
    assert body["reclaimed"] == [ephemeral_label]
    assert body["decision"]["reclaim"] == [ephemeral_label]
    assert c.api.deleted == [created["instance_id"]]
    assert 401 in c.api.instances
    events = audit(c, action="delete")
    assert any(r["reason"] == "idle_reclaim" and r["outcome"] == "ok" for r in events)

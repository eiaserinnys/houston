import json
import time

import pytest
from fastapi.testclient import TestClient

from houston.app import create_app
from houston.core.auth import issue
from houston.core.config import HoustonConfig

PROFILE = {
    "instance": {
        "region": "us-east",
        "type": "g6-standard-2",
        "image": "linode/debian12",
        "tags": ["worker"],
        "hourly_usd": 0.1,
    },
    "systemd": {"service_name": "haniel.service"},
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

AUTOSCALING = {
    "enabled": True,
    "max_ephemeral_nodes": 2,
    "idle_reclaim_minutes": 30,
    "scale_up_queue_threshold": 4,
    "default_ephemeral_profile": "standard",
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
    def __init__(self, instances=None):
        self.instances = {
            i["id"]: i
            for i in (
                instances
                if instances is not None
                else [
                    live_instance(101, "worker-01", "192.0.2.11"),
                    live_instance(302, "label-01", "192.0.2.32"),
                    live_instance(200, "persistent-01", "192.0.2.20"),
                ]
            )
        }
        self.types = {
            "g6-standard-2": {"id": "g6-standard-2", "price": {"hourly": 0.1}}
        }
        self.created = []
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
    def __init__(self):
        self.calls = []

    async def run(self, node, script):
        self.calls.append((node.label, script))
        if "HOUSTON_SNAPSHOT_PY" in script:
            units = {u: True for u in node.healthchecks.systemd_active}
            return json.dumps(
                {
                    "healthchecks": {
                        "systemd_active": units,
                        "http_local": {},
                        "tcp_local": {},
                    }
                }
            )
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

    def make(*, linode=True, guardrails=None, autoscaling=None):
        counter["n"] += 1
        folder = tmp_path / f"case-{counter['n']}"
        folder.mkdir()
        api = FakeLinodeAPI()
        transport = FakeTransport()
        config = {
            "database": str(folder / "test.db"),
            "runpod": {
                "template": {
                    "gpu": {"count": 1, "id": "base"},
                    "env": {"PUBLIC_KEY": "key-a"},
                },
                "hourly": 1,
            },
        }
        if linode:
            config["linode"] = {"inventory": INVENTORY}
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
        client.linode = app.state.linode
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
    return client.call("get", "/v1/audit?provider=linode&" + qs).json()


def test_reconcile_tick_populates_spend_and_unmanaged(build):
    c = build()
    status = c.call("get", "/v1/linode/status", user="worker").json()
    spend = status["spend"]
    assert spend is not None
    assert set(spend) == {
        "nodes",
        "managed_nodes",
        "protected_nodes",
        "unmanaged_nodes",
        "hourly_usd",
        "hourly_limit",
        "max_nodes",
        "last_sync_at",
    }
    assert spend["nodes"] == 3
    assert spend["managed_nodes"] == 3
    assert spend["protected_nodes"] == 1
    assert spend["unmanaged_nodes"] == 0
    assert spend["hourly_usd"] == pytest.approx(0.3)
    assert spend["hourly_limit"] == 1.0
    assert spend["max_nodes"] == 8
    assert isinstance(spend["last_sync_at"], float)
    assert c.call("get", "/v1/status", user="worker").json()["linode"]["nodes"] == 3

    c.api.instances[777] = live_instance(777, "rogue-01", "192.0.2.77")
    c.portal.call(c.linode.reconcile_tick, True)
    spend = c.call("get", "/v1/linode/status", user="worker").json()["spend"]
    assert spend["nodes"] == 4
    assert spend["managed_nodes"] == 3
    assert spend["unmanaged_nodes"] == 1
    assert spend["hourly_usd"] == pytest.approx(0.4)
    listed = c.call("get", "/v1/linode/nodes", user="worker").json()
    assert [u["label"] for u in listed["unmanaged"]] == ["rogue-01"]
    assert {"id", "label", "status", "type", "hourly_usd"} <= set(
        listed["unmanaged"][0]
    )
    assert listed["live_status"]["nodes"] == 4


def test_reconcile_tick_unconfigured_is_noop(build):
    c = build(linode=False)
    assert c.linode.spend_snapshot() is None
    assert c.portal.call(c.linode.reconcile_tick, False) is None
    assert c.linode.spend_snapshot() is None
    assert c.call("get", "/v1/linode/status", user="worker").json()["spend"] is None
    assert c.call("get", "/v1/status", user="worker").json()["linode"] is None


def test_reconcile_tick_autoscaler_reclaims_idle_ephemeral_only(build):
    c = build(
        guardrails={"max_nodes": 12, "max_managed_nodes": 10},
        autoscaling=AUTOSCALING,
    )
    ephemeral = None
    for label, role, lifecycle in [
        ("ep-1", "ephemeral", "ephemeral"),
        ("ep-prot", "ephemeral", "ephemeral"),
        ("static-1", "worker", "static"),
    ]:
        response = c.call(
            "post",
            "/v1/linode/nodes/provision",
            {
                "label": label,
                "profile": "standard",
                "role": role,
                "lifecycle": lifecycle,
                "dry_run": False,
            },
            key=label,
        )
        assert response.status_code == 200, response.text
        if label == "ep-1":
            ephemeral = response.json()
    c.linode.db.execute(
        "update linode_nodes set protected=1 where label=?", ("ep-prot",)
    )
    old = time.time() - 3600
    for label in ("ep-1", "ep-prot", "static-1"):
        c.linode.db.execute(
            "update linode_nodes set updated_at=? where label=?", (old, label)
        )

    assert c.portal.call(c.linode.reconcile_tick, True) is None
    assert c.api.deleted == []

    result = c.portal.call(c.linode.reconcile_tick, False)
    assert result["reclaimed"] == ["ep-1"]
    assert c.api.deleted == [ephemeral["instance_id"]]
    rows = {
        row["label"]: row["state"]
        for row in c.linode.db.execute("select label,state from linode_nodes")
    }
    assert rows["ep-1"] == "deleted"
    assert rows["ep-prot"] == "active"
    assert rows["static-1"] == "active"
    events = audit(c, action="delete")
    assert any(
        r["outcome"] == "ok"
        and r["reason"] == "idle_reclaim"
        and r["actor"] == "autoscaler"
        for r in events
    )
    scale_events = audit(c, action="scale_down")
    assert any(
        r["outcome"] == "ok" and r["actor"] == "autoscaler" for r in scale_events
    )


def test_reconcile_tick_autoscaler_disabled_keeps_idle_ephemeral(build):
    c = build(guardrails={"max_nodes": 12, "max_managed_nodes": 10})
    response = c.call(
        "post",
        "/v1/linode/nodes/provision",
        {
            "label": "ep-2",
            "profile": "standard",
            "role": "ephemeral",
            "lifecycle": "ephemeral",
            "dry_run": False,
        },
        key="ep-2",
    )
    assert response.status_code == 200
    c.linode.db.execute(
        "update linode_nodes set updated_at=? where label=?",
        (time.time() - 3600, "ep-2"),
    )
    assert c.portal.call(c.linode.reconcile_tick, False) is None
    assert c.api.deleted == []


def test_delete_protection_checks_live_id_and_label(build):
    c = build(guardrails={"protected_ids": [302]})
    response = c.call(
        "post", "/v1/linode/nodes/label-01/delete", {"reason": "try"}
    )
    assert response.status_code == 403
    assert "protected_id" in response.json()["reasons"]
    assert c.api.deleted == []

    c2 = build(guardrails={"protected_labels": ["renamed-live"]})
    c2.api.instances[101]["label"] = "renamed-live"
    response = c2.call(
        "post", "/v1/linode/nodes/worker-01/delete", {"reason": "try"}
    )
    assert response.status_code == 403
    assert "protected_label" in response.json()["reasons"]
    assert c2.api.deleted == []


def test_scale_execute_dry_run_default_and_execution(build):
    c = build(autoscaling=AUTOSCALING)
    nodes = [
        {
            "label": "ep-x",
            "lifecycle": "ephemeral",
            "role": "ephemeral",
            "active_sessions": 0,
            "idle_since": 1,
        },
        {
            "label": "static-1",
            "lifecycle": "static",
            "role": "worker",
            "active_sessions": 0,
            "idle_since": 1,
        },
    ]
    response = c.call(
        "post",
        "/v1/linode/scale/execute",
        {"demand": {"queued": 4}, "nodes": nodes, "reason": "preview"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["dry_run"] is True
    assert body["decision"]["scale_up"] == 1
    assert body["decision"]["reclaim"] == ["ep-x"]
    assert body["planned"] == {
        "scale_up": 1,
        "profile": "standard",
        "reclaim": ["ep-x"],
    }
    assert c.api.created == [] and c.api.deleted == []
    assert any(
        r["action"] == "scale" and r["outcome"] == "dry_run" and r["reason"] == "preview"
        for r in audit(c, action="scale")
    )

    executed = c.call(
        "post",
        "/v1/linode/scale/execute",
        {"demand": {"queued": 4}, "reason": "grow", "dry_run": False},
    )
    assert executed.status_code == 200
    result = executed.json()
    assert result["dry_run"] is False
    assert result["decision"]["scale_up"] == 1
    assert len(result["scale_up"]) == 1 and len(c.api.created) == 1

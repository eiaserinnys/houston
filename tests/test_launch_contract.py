from datetime import datetime, timedelta
from io import BytesIO
from urllib.error import HTTPError

import httpx
import pytest

from houston.client import HoustonAPIError, HoustonClient
from houston.providers.runpod.client import RunPod


@pytest.mark.asyncio
async def test_window(monkeypatch):
    def respond(req):
        if req.url.path.endswith("/balance"):
            return httpx.Response(200, json={"balanceAmount": 42})
        assert req.url.path == "/billing/pods"
        start, end = [
            datetime.fromisoformat(req.url.params[k]) for k in ("startTime", "endTime")
        ]
        assert start.utcoffset() == end.utcoffset() == timedelta(0)
        assert end - start == timedelta(days=1)
        return httpx.Response(200, json={"metadata": {"totals": {"totalAmount": 3}}})

    monkeypatch.setenv("RUNPOD_URL", "https://example.com")
    monkeypatch.setenv("RUNPOD_API_KEY", "replace-me")
    client = RunPod()
    await client.http.aclose()
    async with httpx.AsyncClient(
        base_url="https://example.com", transport=httpx.MockTransport(respond)
    ) as http:
        client.http = http
        assert await client.billing() == (42, 3)


def reject(status):
    httpx.Response(
        status,
        text="no instances available",
        request=httpx.Request("POST", "https://example.com"),
    ).raise_for_status()


def read(api, path):
    return api.get(
        "/v1/" + path, headers={"Authorization": "Bearer " + api.tokens["worker"]}
    ).json()


def test_stale(api):
    create = api.f.create

    async def fail(data):
        reject(503)

    api.f.create = fail
    for key in ["a", "b"]:
        assert api.call("acquire", key=key).status_code == 503
    api.f.create = create
    api.tick(api.now + 60)
    assert not read(api, "runpod/verify-zero")["zero"]
    api.tick(api.now + 100)
    assert read(api, "runpod/verify-zero")["zero"]
    assert api.call("acquire", key="a").is_success


def test_lost(api):
    create = api.f.create

    async def lost(data):
        await create(data)
        raise httpx.ReadTimeout("timeout")

    api.f.create = lost
    assert api.call("create", key="lost").status_code == 502
    id = next(iter(api.f.pods))
    api.tick(api.now + 100)
    assert api.f.deleted == [id] and read(api, "runpod/verify-zero")["zero"]
    assert api.pool.db.execute("select count(*) from operations").fetchone()[0] == 0
    assert any(r["reason"] == "create_rollback" for r in read(api, "audit"))


def test_rejections(api):
    create = api.f.create

    async def fail(data):
        reject(400)

    api.f.create = fail
    for _ in range(3):
        body = api.call("acquire").json()
        assert body["failure_kind"] == "gpu_unavailable" and body["retryable"] is True
    api.f.create = create
    assert api.call("acquire").is_success


def test_fallback(api):
    create = api.f.create

    async def launch(data):
        if data["gpu"]["id"] == "first":
            reject(400)
        assert data["env"]["PUBLIC_KEY"] == "replace-me"
        return await create(data)

    api.f.create = launch
    spec = {
        "gpu": "first",
        "gpu_fallbacks": ["second"],
        "image": "example.com/image",
        "disk_gb": 40,
        "holder": "worker-1",
        "ssh_public_key": "replace-me",
        "idle_ttl_minutes": 7,
    }
    assert api.call("acquire", dry_run=True, **spec).json()["gpu_candidates"] == [
        "first",
        "second",
    ]
    assert not api.f.count
    p = api.call("acquire", **spec).json()
    assert p["gpu"] == "second" and len(p["gpu_attempts"]) == 2 and p["disk_gb"] == 40
    assert read(api, "runpod/list")["pods"][0]["holder"] == "worker-1"
    r = api.call("release", pod_id=p["id"], lease_id=p["lease_id"]).json()
    assert r["idle_expires_at"] == pytest.approx(api.now + 25 * 60, abs=3)
    assert api.call("cleanup", "admin").is_success and not api.f.deleted
    assert api.call("acquire", **spec).json()["reused"]


@pytest.mark.parametrize("change", [{"gpu": "second"}, {"image": "other"}])
def test_mismatch(api, change):
    spec = {"gpu": "first", "image": "base"}
    p = api.call("acquire", **spec).json()
    api.call("release", pod_id=p["id"])
    assert not api.call("acquire", **(spec | change)).json()["reused"]


def test_proxy(monkeypatch):
    def fail(*args, **kwargs):
        raise HTTPError("https://example.com", 502, "error", {}, BytesIO(b"<html>"))

    monkeypatch.setattr("houston.client.urlopen", fail)
    with pytest.raises(HoustonAPIError) as err:
        HoustonClient("https://example.com", "replace-me").get("status")
    assert err.value.body == {"detail": "<html>"}


def test_inventory_failure(api):
    async def fail(data):
        reject(503)

    async def unavailable():
        raise httpx.ReadTimeout("inventory")

    api.f.create = fail
    api.call("create", key="a")
    api.f.list = unavailable
    with pytest.raises(httpx.ReadTimeout):
        api.tick(api.now + 100)
    assert not read(api, "runpod/verify-zero")["zero"]
    assert api.call("create", key="a").json()["detail"] == "in_progress"


@pytest.mark.parametrize(
    "status,expected,kind", [(409, 409, "account_limit"), (401, 502, "provider_error")]
)
def test_provider_errors(api, status, expected, kind):
    async def fail(data):
        reject(status)

    api.f.create = fail
    response = api.call("acquire")
    assert response.status_code == expected
    assert response.json()["failure_kind"] == kind
    assert response.json()["retryable"] == (status == 409)
    assert not any(row["action"] == "boot_failed" for row in read(api, "audit"))


@pytest.mark.parametrize(
    "field,state", [("status", "DEAD"), ("desiredStatus", "FAILED")]
)
def test_terminal(api, field, state):
    id = api.call("acquire").json()["id"]
    api.f.pods[id].update(status="RUNNING", desiredStatus="RUNNING")
    api.f.pods[id][field] = state
    api.tick(api.now + 1)
    assert api.f.deleted == [id]


def test_v2_body(api):
    api.pool.cfg.template = {
        "gpu": {"id": "base", "count": 2, "minCudaVersion": "12.4"},
        "image": "base",
        "disk": 30,
        "ports": ["22/tcp"],
        "restarts": {"policy": "NEVER"},
    }
    create = api.f.create

    async def launch(data):
        assert data["gpu"] == {"id": "new", "count": 2, "minCudaVersion": "12.4"}
        assert data["image"] == "img" and data["disk"] == 50 and data["startSsh"]
        assert (
            not {"gpuTypeIds", "imageName", "containerDiskInGb", "supportPublicIp"}
            & data.keys()
        )
        assert data["stopAt"] and data["ports"] == ["22/tcp"]
        assert data["restarts"]["policy"] == "NEVER"
        return await create(data | {"gpu": {"id": "assigned"}})

    api.f.create = launch
    p = api.call("acquire", gpu="new", image="img", disk_gb=50).json()
    assert p["gpu"] == p["actual_gpu"] == "assigned"


def test_gpu_cap(api):
    api.pool.cfg.disk_hourly = 0.02
    p = api.call("acquire", hourly_usd=1).json()
    assert p["hourly_usd"] == 1.02 and not api.f.deleted
    api.call("release", pod_id=p["id"])
    assert api.call("acquire", hourly_usd=1).json()["reused"]


def test_key_match(api):
    api.pool.cfg.template["env"] = {"PUBLIC_KEY": "key-a"}
    p = api.call("acquire").json()
    api.call("release", pod_id=p["id"])
    assert not api.call("acquire", ssh_public_key="key-b").json()["reused"]
    assert api.call("acquire", "other", ssh_public_key="key-a").json()["id"] == p["id"]


def test_rate_per_request(api):
    create = api.f.create

    async def launch(data):
        if data["gpu"]["id"] == "a":
            reject(400)
        return await create(data)

    api.f.create = launch
    for _ in range(10):
        response = api.call("create", gpu="a", gpu_fallbacks=["b"])
        assert response.status_code == 200
        pod_id = response.json()["pod_id"]
        assert api.call("delete", pod_id=pod_id).status_code == 200
    assert api.call("create").status_code == 429


def test_cleanup_filter(api):
    ids = [api.call("acquire").json()["id"] for _ in range(2)]
    for id in ids:
        api.f.pods[id]["status"] = "FAILED"
    assert api.call("cleanup", "admin", pod_id=ids[1]).is_success
    assert api.f.deleted == ids[1:]


def test_assignment(api):
    create = api.f.create
    first = True

    async def launch(data):
        nonlocal first
        if first:
            first = False
            reject(400)
        return await create(data)

    api.f.create = launch
    p = api.call("acquire", gpu="a", gpu_fallbacks=["b"]).json()
    assert (p["requested_gpu"], p["actual_gpu"]) == ("a", "b")
    ready = api.call(f"leases/{p['lease_id']}/ssh-ready", actual_gpu="measured").json()
    assert ready["actual_gpu"] == "measured"
    for row in [
        read(api, "runpod/status?pod_id=" + p["id"]),
        read(api, "runpod/list")["pods"][0],
        read(api, "runpod/pool-status")["pods"][0],
        api.pool.db.execute("select * from runpod_leases").fetchone(),
    ]:
        assert (row["requested_gpu"], row["actual_gpu"]) == ("a", "measured")


@pytest.mark.parametrize("idle", [False, True])
def test_quarantine(api, idle):
    id = api.call("acquire").json()["id"]
    path = f"pods/{id}/quarantine"
    assert api.call(path, "other", reason="driver").status_code == 403
    if idle:
        api.call("release", pod_id=id)
    assert api.call(path, "other" if idle else "worker", reason="driver").is_success
    row = read(api, "runpod/list")["pods"][0]
    assert row["quarantined"] and row["quarantine_reason"] == "driver"
    if not idle:
        api.tick(api.now + 1)
        assert not api.f.deleted
        api.call("release", pod_id=id)
    assert not api.call("acquire", "other").json()["reused"]
    api.tick(api.now + 2)
    assert api.f.deleted == [id]
    events = read(api, "audit")
    assert any(
        e["action"] == "delete" and e["reason"] == "idle_expired" for e in events
    )
    assert any(
        e["action"] == "quarantine"
        and e["resource_id"] == id
        and e["reason"] == "driver"
        for e in events
    )

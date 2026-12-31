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
        if data["gpuTypeIds"] == ["first"]:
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
    assert r["idle_expires_at"] == pytest.approx(api.now + 420, abs=3)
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

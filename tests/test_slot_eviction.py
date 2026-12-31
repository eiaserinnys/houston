import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest

from houston.core import audit


def fill(api, max_pods=3):
    leased = api.call("acquire").json()["pod_id"]
    early = api.call("acquire").json()["pod_id"]
    late = api.call("acquire").json()["pod_id"]
    assert api.call("release", pod_id=early, idle_ttl_minutes=5).is_success
    assert api.call("release", pod_id=late, idle_ttl_minutes=10).is_success
    api.pool.cfg.max_pods = max_pods
    return leased, early, late


def states(api, ids):
    rows = api.pool.db.execute(
        f"select id,state from runpod_pods where id in ({','.join('?' * len(ids))})",
        tuple(ids),
    ).fetchall()
    return {r["id"]: r["state"] for r in rows}


@pytest.mark.parametrize("extra", [{"pool": "other"}, {"image": "other-image"}])
def test_evicts_earliest_idle(api, extra):
    leased, early, late = fill(api)
    api.pool.cfg.pool_limit = 3
    api.pool.cfg.burn_limit = 3.5
    seen = []
    create = api.f.create

    async def observe(data):
        seen.append(len(api.f.pods))
        return await create(data)

    api.f.create = observe
    response = api.call("acquire", **extra)
    assert response.status_code == 200
    assert not response.json()["reused"]
    assert api.f.deleted == [early]
    assert seen and all(n < 3 for n in seen)
    assert states(api, [leased, late]) == {leased: "leased", late: "idle"}
    events = audit.query(api.pool.db, action="delete")
    assert {e["resource_id"] for e in events} == {early}
    assert any(
        e["reason"] == "slot_evict_idle" and e["outcome"] == "ok" for e in events
    )


@pytest.mark.parametrize("mode", ["all_leased", "quarantined", "over_limit"])
def test_no_evictable_idle(api, mode):
    if mode == "all_leased":
        leased = api.call("acquire").json()["pod_id"]
        api.call("acquire")
        api.pool.cfg.max_pods = 2
    elif mode == "quarantined":
        p = api.call("acquire").json()["pod_id"]
        api.call("release", pod_id=p)
        r = api.post(
            f"/v1/runpod/pods/{p}/quarantine",
            json={"reason": "unhealthy"},
            headers={"Authorization": "Bearer " + api.tokens["worker"]},
        )
        assert r.is_success
        api.pool.cfg.max_pods = 1
    else:
        fill(api)
        api.f.pods["external"] = {"id": "external", "costPerHr": 1}
        api.tick(api.now)
        api.pool.cfg.max_pods = 2
    response = api.call("acquire", pool="other")
    assert response.status_code == 409
    assert response.json()["failure_kind"] == "account_limit"
    assert api.f.deleted == []
    if mode == "all_leased":
        assert states(api, [leased]) == {leased: "leased"}


def test_rate_rejection_keeps_idle(api):
    _leased, early, late = fill(api)
    now = time.time()
    for _ in range(10):
        api.pool.db.execute(
            "insert into audit_events values(NULL,?,?,?,?,?,?,?)",
            (now, "runpod", "create", "x", "worker", "cold", "ok"),
        )
    response = api.call("acquire", pool="other")
    assert response.status_code == 429
    assert response.json()["failure_kind"] == "rate"
    assert api.f.deleted == []
    assert states(api, [early, late]) == {early: "idle", late: "idle"}


def test_budget_rejection_keeps_idle(api):
    _leased, early, late = fill(api)
    api.f.balance = 4
    api.pool.billing.cached = None
    response = api.call("acquire", pool="other")
    assert response.status_code == 429
    assert response.json()["detail"] == "budget"
    assert api.f.deleted == []
    assert states(api, [early, late]) == {early: "idle", late: "idle"}


def test_concurrent_requests(api):
    fill(api)
    api.pool.cfg.pool_limit = 3
    api.pool.cfg.burn_limit = 3.5
    seen = []
    create = api.f.create

    async def observe(data):
        seen.append(len(api.f.pods))
        return await create(data)

    api.f.create = observe
    with ThreadPoolExecutor(2) as ex:
        responses = list(
            ex.map(lambda _: api.call("acquire", pool="other"), range(2))
        )
    ok = sum(r.status_code == 200 for r in responses)
    assert ok == len(api.f.deleted)
    assert ok >= 1
    assert all(n < 3 for n in seen)
    assert len(api.f.pods) <= 3


def test_delete_failure_blocks_eviction_until_swept(api):
    leased, early, late = fill(api)
    attempts = []
    delete_pod = api.f.delete_pod

    async def fail_first(id):
        attempts.append(id)
        if len(attempts) == 1:
            raise httpx.ConnectError("boom")
        return await delete_pod(id)

    api.f.delete_pod = fail_first
    first = api.call("acquire", key="a", pool="other")
    assert first.status_code == 409
    assert first.json()["failure_kind"] == "account_limit"
    assert api.f.deleted == []
    assert states(api, [early]) == {early: "reaping"}
    again = api.call("acquire", key="a", pool="other")
    assert again.status_code == 409
    assert again.json()["failure_kind"] == "account_limit"
    assert api.f.deleted == []
    assert attempts == [early]
    api.tick(api.now)
    assert api.f.deleted == [early]
    ok = api.call("acquire", key="a", pool="other")
    assert ok.status_code == 200
    assert late not in api.f.deleted
    assert states(api, [leased, late]) == {leased: "leased", late: "idle"}

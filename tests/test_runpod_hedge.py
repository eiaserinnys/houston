import time

import pytest


def test_shared_pool_release_applies_idle_ttl_floor(api):
    pod_id = api.call("acquire").json()["pod_id"]
    response = api.call("release", pod_id=pod_id, idle_ttl_minutes=1)
    assert response.is_success
    expected = api.now + 25 * 60
    assert response.json()["idle_expires_at"] == pytest.approx(expected, abs=3)
    row = api.pool.db.execute(
        "select state,idle_until from runpod_pods where id=?", (pod_id,)
    ).fetchone()
    assert row["state"] == "idle"
    assert row["idle_until"] == pytest.approx(expected, abs=3)


def test_dedicated_pool_release_keeps_requested_idle_ttl(api):
    pod_id = api.call("acquire", pool="dedicated").json()["pod_id"]
    response = api.call("release", pod_id=pod_id, idle_ttl_minutes=1)
    assert response.is_success
    assert response.json()["idle_expires_at"] == pytest.approx(api.now + 60, abs=3)


def test_hedge_uses_reduced_create_rate_window(api):
    now = time.time()
    for _ in range(12):
        api.pool.db.execute(
            "insert into audit_events values(NULL,?,?,?,?,?,?,?)",
            (now - 1200, "runpod", "create", "x", "worker", "cold", "ok"),
        )
    blocked = api.call("acquire", hedge=True)
    assert blocked.status_code == 429
    assert blocked.json()["detail"] == "rate"
    assert blocked.json()["failure_kind"] == "rate"
    assert blocked.json()["retryable"] is True
    assert api.call("acquire").is_success


def test_hedge_does_not_evict_idle_at_account_limit(api):
    api.pool.cfg.burn_limit = 9
    idle = api.call("acquire", gpu="spare").json()["pod_id"]
    assert api.call("release", pod_id=idle).is_success
    for _ in range(7):
        assert api.call("acquire").is_success
    assert len(api.f.pods) == 8
    blocked = api.call("acquire", hedge=True)
    assert blocked.status_code == 409
    assert blocked.json()["failure_kind"] == "account_limit"
    assert api.f.deleted == []
    row = api.pool.db.execute(
        "select state from runpod_pods where id=?", (idle,)
    ).fetchone()
    assert row["state"] == "idle"
    created = api.call("acquire")
    assert created.status_code == 200
    assert api.f.deleted == [idle]
    assert created.json()["pod_id"] != idle

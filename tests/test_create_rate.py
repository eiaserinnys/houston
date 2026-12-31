import time

import httpx

from houston.core import audit
from houston.providers.runpod import pool as pool_module


class Clock:
    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now


def freeze(monkeypatch, api):
    clock = Clock(api.now)
    monkeypatch.setattr(audit, "time", clock)
    monkeypatch.setattr(pool_module, "time", clock)
    return clock


def out_of_stock():
    httpx.Response(
        400,
        text="no instances available",
        request=httpx.Request("POST", "https://example.com"),
    ).raise_for_status()


def create_and_delete(api):
    response = api.call("create")
    assert response.status_code == 200
    pod_id = response.json()["pod_id"]
    assert api.call("delete", pod_id=pod_id).status_code == 200


def test_failed_creates_do_not_count(api, monkeypatch):
    clock = freeze(monkeypatch, api)
    create = api.f.create

    async def fail(data):
        out_of_stock()

    api.f.create = fail
    for _ in range(8):
        assert api.call("create").status_code == 503
    clock.now += 700
    for _ in range(8):
        assert api.call("create").status_code == 503
    clock.now += 20
    api.f.create = create
    response = api.call("create")
    assert response.status_code == 200
    assert response.json()["pod_id"]


def test_out_of_stock_creates_do_not_rate_limit(api, monkeypatch):
    freeze(monkeypatch, api)
    create = api.f.create

    async def fail(data):
        out_of_stock()

    api.f.create = fail
    for _ in range(10):
        assert api.call("create").status_code == 503
    api.f.create = create
    response = api.call("create")
    assert response.status_code == 200
    assert response.json()["pod_id"]


def test_created_pods_rate_limit_and_retry(api, monkeypatch):
    clock = freeze(monkeypatch, api)
    for _ in range(9):
        create_and_delete(api)
    clock.now += 610
    for _ in range(6):
        create_and_delete(api)
    blocked = api.call("create")
    assert blocked.status_code == 429
    assert blocked.json() == {
        "detail": "rate",
        "failure_kind": "rate",
        "retryable": True,
        "retry_after_sec": 2991,
    }
    clock.now += 2991 - 2
    early = api.call("create")
    assert early.status_code == 429
    assert early.json()["retry_after_sec"] == 2
    clock.now += 2
    assert api.call("create").status_code == 200


def test_ten_minute_window_retry_after(api, monkeypatch):
    clock = freeze(monkeypatch, api)
    for _ in range(10):
        create_and_delete(api)
    blocked = api.call("create")
    assert blocked.status_code == 429
    assert blocked.json() == {
        "detail": "rate",
        "failure_kind": "rate",
        "retryable": True,
        "retry_after_sec": 601,
    }
    clock.now += 601 - 2
    assert api.call("create").status_code == 429
    clock.now += 2
    assert api.call("create").status_code == 200


def test_linode_creates_do_not_count(api):
    db = api.pool.db
    now = time.time()
    for _ in range(20):
        for outcome in ("intent", "ok"):
            db.execute(
                "insert into audit_events values(NULL,?,?,?,?,?,?,?)",
                (now, "linode", "create", "node", "admin", "cold", outcome),
            )
    response = api.call("create")
    assert response.status_code == 200
    assert response.json()["pod_id"]

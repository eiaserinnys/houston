from concurrent.futures import ThreadPoolExecutor


def test_flow(api):
    p = api.call("acquire").json()["pod_id"]
    assert p.startswith("hou-")
    for op in ["ssh-ready", "renew"]:
        assert api.call(op, pod_id=p).is_success
    assert api.call("release", pod_id=p, terminate=True).json()["terminate_blocked"]
    with ThreadPoolExecutor(2) as ex:
        rows = list(ex.map(lambda _: api.call("acquire").json(), range(2)))
    assert sum(x["reused"] for x in rows) == 1 and len({x["pod_id"] for x in rows}) == 2
    api.pool.cfg.pool_limit = 2
    r = api.call("acquire")
    assert (
        r.status_code == 409
        and r.json()["failure_kind"] == "pool_limit"
        and r.json()["retryable"]
        and r.json()["retry_after_sec"] == 5
    )


def test_key(api):
    with ThreadPoolExecutor(2) as ex:
        rows = list(ex.map(lambda _: api.call("acquire", key="a"), range(2)))
    assert sorted(r.status_code for r in rows) == [200, 409]
    assert api.call("acquire", key="a").json() == next(
        r.json() for r in rows if r.is_success
    )
    assert (
        api.call("acquire", key="a", minutes=2).status_code == 409 and api.f.count == 1
    )


def test_expiry(api):
    p = api.call("acquire").json()["pod_id"]
    api.call("ssh-ready", pod_id=p)

    def expire():
        api.pool.db.execute(
            "update runpod_leases set expires_at=1 where pod_id=?", (p,)
        )

    expire()
    api.tick(api.now + 100)
    assert api.call("acquire", "other").json()["pod_id"] != p
    assert api.call("renew", pod_id=p).is_success
    expire()
    api.tick(api.now + 310)
    assert p in api.f.deleted


def test_once(api):
    p = api.call("create").json()["pod_id"]
    assert api.call("acquire").json()["pod_id"] != p
    assert api.call("delete", pod_id=p).is_success


def test_admin_shared_release_keeps_idle(api):
    p = api.call("acquire", "admin").json()["pod_id"]
    r = api.call("release", "admin", pod_id=p, terminate=True)
    assert r.json()["terminate_blocked"]
    row = api.pool.db.execute(
        "select state from runpod_pods where id=?", (p,)
    ).fetchone()
    assert row[0] == "idle"
    assert not api.f.deleted
    assert api.call("acquire").json()["pod_id"] == p


def test_admin_dedicated_release_deletes(api):
    p = api.call("acquire", "admin", pool="dedicated").json()["pod_id"]
    r = api.call("release", "admin", pod_id=p, terminate=True)
    assert r.json()["deleted"] and api.f.deleted == [p]

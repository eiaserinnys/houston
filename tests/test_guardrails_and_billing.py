import pytest

from houston.core.alerts import alert


@pytest.mark.parametrize("balance,spend", [(4, 0), (90, 50)])
def test_budget(api, balance, spend):
    api.f.balance, api.f.spend = balance, spend
    api.pool.billing.cached = None
    assert api.call("acquire").status_code == 429


def test_rate(api):
    for _ in range(10):
        p = api.call("create").json()["pod_id"]
        api.call("delete", pod_id=p)
    assert api.call("create").status_code == 429


def test_breaker(api):
    p = api.call("acquire").json()["pod_id"]
    api.call("ssh-ready", pod_id=p)
    api.call("release", pod_id=p)
    for _ in range(4):
        api.call("create")
    api.tick(api.now + 650)
    assert len(api.f.deleted) == 3
    api.tick(api.now + 660)
    assert len(api.f.deleted) == 4
    assert api.call("create").status_code == 429
    assert api.call("acquire").json()["reused"]


def test_alert(api):
    db = api.pool.db
    assert alert(db, "x", 1, 1)
    assert not alert(db, "x", 1, 60)
    assert alert(db, "x", 2, 61)
    assert alert(db, "x", 2, 22000)
    api.call("create")
    api.portal.call(api.app.state.scheduler.step, api.now + 1000)
    assert (
        not api.f.deleted
        and db.execute(
            "select active from alert_states where alert_key='clock'"
        ).fetchone()[0]
    )


def test_billing(api):
    api.call("create")
    api.f.balance = 120
    api.tick(api.now + 5)
    v = api.pool.billing.snapshot
    assert v["active_burn_per_hr"] == 1 and v["runway_hours"] == 100
    api.tick(api.now + 901)

    def drift():
        return api.pool.db.execute(
            "select active from alert_states where alert_key='drift' and active=1"
        ).fetchone()

    assert not drift()
    api.f.balance = 110
    api.tick(api.now + 1802)
    assert drift()

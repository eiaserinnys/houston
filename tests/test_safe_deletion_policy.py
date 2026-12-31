import ast
from pathlib import Path

from houston.core.destroy import DestroyBasis
from houston.providers.runpod.reaper import evaluate_deletion_basis as basis


def test_linode_gate():
    calls = [
        p
        for p in Path("src/houston").rglob("*.py")
        for n in ast.walk(ast.parse(p.read_text()))
        if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "delete_instance"
    ]
    assert calls == [Path("src/houston/providers/linode/destroyer.py")]
    assert DestroyBasis.REPLACED == "node_replaced"
    assert DestroyBasis.SCALE_DOWN == "idle_reclaim"


def test_gate():
    calls = [
        p
        for p in Path("src/houston").rglob("*.py")
        for n in ast.walk(ast.parse(p.read_text()))
        if isinstance(n, ast.Call) and getattr(n.func, "attr", "") == "delete_pod"
    ]
    assert calls == [Path("src/houston/providers/runpod/reaper.py")]


def test_policy():
    p = {"state": "leased", "created": 0, "lifetime": 10000}
    for snap in [{}, None, {"error": True}]:
        assert not basis(p, None, snap, 500, 0, 300)
    for changes, snap, expected in [
        ({}, {"desiredStatus": "TERMINATED"}, "provider_terminal"),
        ({}, {"stopAt": 400}, "stop_at_passed"),
        ({"state": "idle", "idle_until": 400}, {}, "idle_expired"),
        ({"lifetime": 400}, {}, "max_lifetime"),
        ({"boot_deadline_epoch": 400}, {}, "boot_deadline"),
    ]:
        assert basis(p | changes, None, snap, 500, 0, 300) == expected


def test_observation(api):
    p = api.call("acquire").json()["pod_id"]
    for _ in range(2):
        assert api.call("ssh-ready", pod_id=p).json()["boot_deadline_epoch"] is None
    api.f.pods["external"] = {"id": "external", "desiredStatus": "TERMINATED"}

    async def missing():
        return [api.f.pods["external"]]

    api.f.list = missing
    api.tick(api.now + 700)
    assert not api.f.deleted
    api.pool.cfg.max_pods = 2
    assert api.call("acquire").json()["failure_kind"] == "account_limit"

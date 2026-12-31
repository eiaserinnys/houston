from houston.core.auth import revoke


def test_permissions(api):
    assert api.get("/v1/status").status_code == 401
    api.tokens["bad"] = "wrong"
    assert api.call("acquire", "bad").status_code == 401
    revoke(api.pool.db, "other")
    assert api.call("acquire", "other").status_code == 401
    p = api.call("acquire").json()["pod_id"]
    assert api.call("delete", pod_id=p).json()["detail"] == "shared_pool_protected"
    assert api.call("cleanup", all=True).status_code == 403
    for op in ["renew", "release"]:
        assert api.call(op, pod_id=p).is_success
    assert api.call("delete", "admin", pod_id=p).is_success
    rows = api.get(
        "/v1/audit", headers={"Authorization": "Bearer " + api.tokens["admin"]}
    ).json()
    assert all(r["actor"] and r["reason"] and r["outcome"] for r in rows)
    assert {"create", "acquire", "renew", "release", "delete"} <= {
        r["action"] for r in rows
    }
    assert any(r["outcome"] == "denied" for r in rows)

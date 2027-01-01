def idle_pair(api, first_gpu, second_gpu):
    first = api.call("acquire", gpu=first_gpu).json()["id"]
    second = api.call("acquire", gpu=second_gpu).json()["id"]
    for pod in (first, second):
        api.call("release", pod_id=pod).raise_for_status()
    api.pool.db.execute(
        "update runpod_pods set idle_until=? where id=?", (api.now + 60, first)
    )
    return first, second


def test_prefer_requested_gpu(api):
    _, preferred = idle_pair(api, "A5000", "RTX 4090")
    result = api.call("acquire", gpu="RTX 4090", gpu_fallbacks=["A5000"]).json()
    assert result["reused"] and result["id"] == preferred


def test_exclude_first_idle_pod(api):
    first, second = idle_pair(api, "base", "base")
    result = api.call("acquire", exclude_pods=[first]).json()
    assert result["reused"] and result["id"] == second

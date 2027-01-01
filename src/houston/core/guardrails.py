from fastapi import HTTPException

RATE_WINDOWS = ((600, 10), (3600, 15))
HEDGE_RATE_WINDOWS = ((600, 8), (3600, 12))


def capacity(reason):
    raise HTTPException(
        409,
        {
            "detail": reason,
            "failure_kind": reason,
            "retryable": True,
            "retry_after_sec": 5,
        },
    )


def evict_idle(rows, slots, over):
    if over or slots or any(r["state"] in ("reaping", "rollback") for r in rows):
        return None
    idle = [r for r in rows if r["state"] == "idle" and r["quarantined_at"] is None]
    if not idle:
        return None
    return min(idle, key=lambda r: r["idle_until"])["id"]


def check(pool, now, group, hedge=False):
    db, c = pool.db, pool.cfg
    rows = db.execute(
        "select * from runpod_pods where state not in ('deleted','terminated_externally')"
    ).fetchall()
    slots = db.execute("select name from runpod_slot_reservations").fetchall()
    ids = {r["id"] for r in rows}
    total = len(ids | pool.remote.keys()) + len(slots)
    evict = None
    if total >= c.max_pods:
        if hedge:
            capacity("account_limit")
        evict = evict_idle(rows, slots, total > c.max_pods)
        if evict is None:
            capacity("account_limit")
        rows = [r for r in rows if r["id"] != evict]
    if (
        sum(r["pool"] == group for r in rows)
        + sum(r["name"].startswith(f"hou-{group}-") for r in slots)
        >= c.pool_limit
        or len(slots) >= c.parallel
    ):
        capacity("pool_limit")
    recent = db.execute(
        "select action,at from audit_events where action in ('boot_failed','boot_ready') order by id desc limit 3"
    ).fetchall()
    if (
        len(recent) == 3
        and all(r[0] == "boot_failed" for r in recent)
        and recent[0][1] > now - 600
    ):
        raise HTTPException(429, "breaker")
    b = pool.billing.snapshot
    price = c.hourly + c.disk_hourly
    burn = sum(r["rate"] for r in rows) + sum(
        v for k, v in pool.remote.items() if k not in ids
    )
    if (
        b["balance"] < c.floor
        or b["spend_24h"] >= c.daily_limit
        or price > c.hourly_limit
        or burn + price * (1 + len(slots)) > c.burn_limit
    ):
        raise HTTPException(429, "budget")
    return evict


def check_rate(db, now, windows=RATE_WINDOWS):
    # An ok 'cold' row marks a created pod; the /create echo, dry runs and replays log 'requested'.
    condition = (
        "provider='runpod' and action='create' and outcome='ok' and reason='cold'"
    )
    waits = []
    for seconds, limit in windows:
        rows = db.execute(
            f"select at from audit_events where {condition} and at>=?"
            " order by at desc limit ?",
            (now - seconds, limit),
        ).fetchall()
        if len(rows) >= limit:
            waits.append(int(rows[-1][0] + seconds - now) + 1)
    if waits:
        raise HTTPException(
            429,
            {
                "detail": "rate",
                "failure_kind": "rate",
                "retryable": True,
                "retry_after_sec": max(waits),
            },
        )

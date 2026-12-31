from fastapi import HTTPException

from ...core.audit import record


def _deny(provider, spec, actor, status, reason):
    record(
        provider.db,
        "create",
        actor,
        spec.label,
        reason,
        "denied",
        "linode",
    )
    raise HTTPException(
        status,
        {
            "detail": reason,
            "failure_kind": reason,
            "retryable": status == 429,
            "retry_after_sec": 5,
        },
    )


async def check_create(provider, spec, now, actor, extra=1):
    g = provider.guardrails
    db = provider.db
    instances = await provider.api.list_instances()
    if len(instances) + extra > g.max_nodes:
        _deny(provider, spec, actor, 409, "max_nodes")
    managed = db.execute(
        "select count(*) from linode_nodes where state != 'deleted'"
    ).fetchone()[0]
    if managed + extra > g.max_managed_nodes:
        _deny(provider, spec, actor, 409, "max_managed_nodes")
    types = {t["id"]: t for t in await provider.api.list_types()}

    def hourly(type_id):
        entry = types.get(type_id) or {}
        return float((entry.get("price") or {}).get("hourly") or 0)

    price = (
        spec.instance.hourly_usd
        if spec.instance.hourly_usd is not None
        else hourly(spec.instance.type)
    )
    if price > g.per_node_hourly_limit:
        _deny(provider, spec, actor, 429, "per_node_hourly_limit")
    burn = sum(hourly(instance.get("type")) for instance in instances)
    if burn + price * extra > g.hourly_limit:
        _deny(provider, spec, actor, 429, "hourly_limit")
    for seconds, limit, reason in (
        (600, g.create_rate_10m, "create_rate_10m"),
        (3600, g.create_rate_1h, "create_rate_1h"),
    ):
        count = db.execute(
            "select count(*) from audit_events where provider='linode' and action='create'"
            " and outcome='intent' and at>=?",
            (now - seconds,),
        ).fetchone()[0]
        if count >= limit:
            _deny(provider, spec, actor, 429, reason)
    return {
        "projected_nodes": len(instances) + extra,
        "projected_burn_usd": round(burn + price * extra, 4),
        "hourly_usd": price,
    }

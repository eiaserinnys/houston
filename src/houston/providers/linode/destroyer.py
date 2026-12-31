from fastapi import HTTPException

from ...core.audit import record
from ...core.destroy import DestroyProof


def protection_reasons(spec, live, guardrails):
    reasons = []
    if spec.protected:
        reasons.append("protected_flag")
    if spec.role == "persistent":
        reasons.append("persistent_role")
    tags = set(spec.tags) | set((live or {}).get("tags") or [])
    for tag in guardrails.protected_tags:
        if tag in tags:
            reasons.append(f"protected_tag:{tag}")
    live = live or {}
    ids = [i for i in (spec.instance_id, live.get("id")) if i is not None]
    if any(i in guardrails.protected_ids for i in ids):
        reasons.append("protected_id")
    labels = [l for l in (spec.label, live.get("label")) if l]
    if any(l in guardrails.protected_labels for l in labels):
        reasons.append("protected_label")
    return reasons


def check_delete_protection(provider, spec, live, *, actor):
    reasons = protection_reasons(spec, live, provider.guardrails)
    if reasons:
        record(
            provider.db,
            "delete",
            actor,
            spec.label,
            "protected_node",
            "denied",
            "linode",
        )
        raise HTTPException(403, {"detail": "protected_node", "reasons": reasons})


def _mark_deleted(db, spec, live, basis, now):
    values = (
        spec.profile,
        (live or {}).get("id") or spec.instance_id,
        spec.host,
        spec.role,
        spec.lifecycle,
        int(spec.protected),
        basis.value,
        now,
    )
    row = db.execute(
        "select 1 from linode_nodes where label=?", (spec.label,)
    ).fetchone()
    if row:
        db.execute(
            "update linode_nodes set state='deleted',basis=?,updated_at=? where label=?",
            (basis.value, now, spec.label),
        )
        return
    db.execute(
        "insert into linode_nodes(label,profile,instance_id,host,role,lifecycle,protected,state,basis,spec_json,created_at,updated_at)"
        " values(?,?,?,?,?,?,?,'deleted',?,?,?,?)",
        (spec.label, *values[:-1], spec.model_dump_json(), now, now),
    )


async def destroy_node(
    provider, spec, live, basis, actor, now, enforce_protection=True
):
    db = provider.db
    if enforce_protection:
        check_delete_protection(provider, spec, live, actor=actor)
    DestroyProof(spec.label, basis, actor).authorize(db, "linode")
    instance_id = (live or {}).get("id") or spec.instance_id
    try:
        if instance_id is not None:
            await provider.api.delete_instance(instance_id)
    except Exception:
        record(db, "delete", actor, spec.label, basis.value, "failed", "linode")
        raise
    _mark_deleted(db, spec, live, basis, now)
    record(db, "delete", actor, spec.label, basis.value, "ok", "linode")

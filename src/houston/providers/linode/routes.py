import time
import uuid

from fastapi import Depends, Header, HTTPException
from pydantic import BaseModel, Field

from ...core.audit import record
from ...core.auth import admin, worker
from ...core.destroy import DestroyBasis
from .apply import ApplyRequest, apply_drift
from .autoscaler import FleetNode, FleetSnapshot, ScaleDemand
from .destroyer import destroy_node
from .drift import collect_node_drift
from .lifecycle import (
    DeleteRequest,
    ProvisionRequest,
    ReplaceRequest,
    delete_node,
    provision_node,
    replace_node,
)
from .templates import render_node_bundle


class DriftRequest(BaseModel, extra="forbid"):
    node: str | None = None
    skip_ssh: bool = False


class ScaleEvaluateRequest(BaseModel, extra="forbid"):
    demand: ScaleDemand = Field(default_factory=ScaleDemand)
    nodes: list[FleetNode] | None = None


class ScaleExecuteRequest(ScaleEvaluateRequest):
    dry_run: bool = True
    reason: str = "autoscale"


def register(app, provider):
    prefix = "/v1/linode"

    @app.get(prefix + "/status")
    async def status(user=Depends(worker)):
        configured = provider.configured
        return {
            "provider": "linode",
            "phase": 2,
            "configured": configured,
            "status": "ready" if configured else "standby",
            "capabilities": [
                "plan",
                "render",
                "drift",
                "apply",
                "provision",
                "replace",
                "delete",
                "scale",
            ],
            "spend": provider.spend_snapshot(),
        }

    @app.get(prefix + "/nodes")
    async def nodes(user=Depends(worker)):
        return {
            "nodes": provider.list_nodes(),
            "unmanaged": provider.unmanaged_instances(),
            "live_status": provider.spend_snapshot(),
        }

    @app.get(prefix + "/plan")
    async def plan(node: str | None = None, user=Depends(worker)):
        if node:
            specs = [provider.resolve_node(node)]
        else:
            specs = provider.inventory_specs()
        return {
            "nodes": [
                {
                    "label": spec.label,
                    "profile": spec.profile,
                    "resolved": spec.model_dump(),
                }
                for spec in specs
            ]
        }

    @app.get(prefix + "/nodes/{label}/render")
    async def render(label: str, user=Depends(worker)):
        provider.require_configured()
        spec = provider.resolve_node(label)
        return render_node_bundle(spec)

    @app.post(prefix + "/drift")
    async def drift(args: DriftRequest, user=Depends(worker)):
        if not provider.configured:
            return {"nodes": []}
        if args.node:
            specs = [provider.resolve_node(args.node)]
        else:
            specs = provider.inventory_specs()
        return {
            "nodes": [
                await collect_node_drift(provider, spec, args.skip_ssh)
                for spec in specs
            ]
        }

    @app.post(prefix + "/apply")
    async def apply(args: ApplyRequest, user=Depends(admin)):
        provider.require_configured()
        return await apply_drift(provider, args, user, time.time())

    @app.post(prefix + "/nodes/provision")
    async def provision(
        args: ProvisionRequest,
        user=Depends(admin),
        idempotency_key: str | None = Header(None),
    ):
        provider.require_configured()
        return await provision_node(provider, user, args, idempotency_key, time.time())

    @app.post(prefix + "/nodes/{label}/replace")
    async def replace(
        label: str,
        args: ReplaceRequest,
        user=Depends(admin),
        idempotency_key: str | None = Header(None),
    ):
        provider.require_configured()
        return await replace_node(
            provider, user, label, args, idempotency_key, time.time()
        )

    @app.post(prefix + "/nodes/{label}/delete")
    async def delete(label: str, args: DeleteRequest, user=Depends(admin)):
        provider.require_configured()
        return await delete_node(provider, user, label, args, time.time())

    @app.post(prefix + "/scale/evaluate")
    async def scale_evaluate(args: ScaleEvaluateRequest, user=Depends(worker)):
        if args.nodes is not None:
            fleet = FleetSnapshot(nodes=args.nodes)
        else:
            fleet = provider.fleet_snapshot()
        decision = provider.policy.evaluate(args.demand, fleet, time.time())
        return decision.model_dump()

    @app.post(prefix + "/scale/execute")
    async def scale_execute(args: ScaleExecuteRequest, user=Depends(admin)):
        provider.require_configured()
        now = time.time()
        if args.nodes is not None:
            fleet = FleetSnapshot(nodes=args.nodes)
        else:
            fleet = provider.fleet_snapshot()
        decision = provider.policy.evaluate(args.demand, fleet, now)
        if args.dry_run:
            record(
                provider.db, "scale", user.name, "fleet", args.reason, "dry_run", "linode"
            )
            return {
                "dry_run": True,
                "decision": decision.model_dump(),
                "planned": {
                    "scale_up": decision.scale_up,
                    "profile": decision.profile,
                    "reclaim": list(decision.reclaim),
                },
            }
        created = []
        for _ in range(decision.scale_up):
            label = f"ephemeral-{int(now)}-{uuid.uuid4().hex[:6]}"
            result = await provision_node(
                provider,
                user,
                ProvisionRequest(
                    label=label,
                    profile=decision.profile,
                    role="ephemeral",
                    lifecycle="ephemeral",
                    dry_run=False,
                    reason=args.reason,
                ),
                None,
                now,
            )
            record(provider.db, "scale_up", user.name, label, args.reason, "ok", "linode")
            created.append(result)
        nodes_by_label = {node.label: node for node in fleet.nodes}
        reclaimed = []
        for label in decision.reclaim:
            node = nodes_by_label.get(label)
            if node is None:
                continue
            if not (
                node.lifecycle == "ephemeral"
                and not node.protected
                and node.role != "persistent"
                and node.active_sessions == 0
            ):
                continue
            try:
                spec = provider.resolve_node(label)
            except HTTPException:
                continue
            live = await provider.find_instance(spec)
            if live is None:
                continue
            await destroy_node(
                provider, spec, live, DestroyBasis.SCALE_DOWN, user.name, now
            )
            record(
                provider.db, "scale_down", user.name, label, args.reason, "ok", "linode"
            )
            reclaimed.append(label)
        return {
            "dry_run": False,
            "decision": decision.model_dump(),
            "scale_up": created,
            "reclaimed": reclaimed,
        }

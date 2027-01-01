import json
import os
import time

from fastapi import HTTPException

from ...core.audit import record
from ...core.config import LinodeAutoscalingConfig, LinodeGuardrailConfig
from ...core.destroy import DestroyBasis
from .autoscaler import FleetNode, FleetSnapshot, ScaleDemand, ThresholdScalePolicy
from .client import LinodeAPI
from .destroyer import destroy_node, protection_reasons
from .spec import LinodeInventory, ResolvedNodeSpec, load_inventory
from .transport import SSHTransport


class LinodeProvider:
    name = "linode"

    def __init__(self, db, api, cfg, transport=None):
        self.db = db
        self.cfg = cfg
        self.api = api
        self.transport = transport
        self.owns_api = False
        self.inventory = None
        self.live = {}
        self.types = {}
        self.last_sync_at = None
        self.poll_interval = 5.0
        self.apply_health_timeout = 180.0
        self.instance_timeout = 300.0
        self.ssh_timeout = 300.0
        if cfg is not None:
            if cfg.inventory:
                self.inventory = LinodeInventory.model_validate(cfg.inventory)
            elif cfg.inventory_path:
                self.inventory = load_inventory(cfg.inventory_path)
            if self.api is None:
                token = os.environ[cfg.token_env]
                self.api = LinodeAPI(cfg.api_url, token)
                self.owns_api = True
            if self.transport is None:
                self.transport = SSHTransport(cfg.ssh)
        autoscaling = cfg.autoscaling if cfg is not None else LinodeAutoscalingConfig()
        self.policy = ThresholdScalePolicy(autoscaling)

    @property
    def configured(self):
        return self.cfg is not None and self.api is not None

    @property
    def guardrails(self):
        return self.cfg.guardrails if self.cfg is not None else LinodeGuardrailConfig()

    def require_configured(self):
        if not self.configured:
            raise HTTPException(503, "linode_unconfigured")

    def register_routes(self, app):
        from .routes import register

        register(app, self)

    async def reconcile_tick(self, observe_only):
        if not self.configured:
            return None
        now = time.time()
        instances = await self.api.list_instances()
        if not self.types:
            self.types = {t["id"]: t for t in await self.api.list_types()}
        self.live = {inst["id"]: inst for inst in instances}
        self.last_sync_at = now
        if observe_only or not self.cfg.autoscaling.enabled:
            return None
        decision = self.policy.evaluate(ScaleDemand(), self.fleet_snapshot(), now)
        reclaimed = []
        for label in decision.reclaim:
            try:
                spec = self.resolve_node(label)
            except HTTPException:
                continue
            if (
                spec.lifecycle != "ephemeral"
                or spec.protected
                or spec.role == "persistent"
            ):
                continue
            live = self._live_for(spec)
            if live is None:
                continue
            await destroy_node(
                self, spec, live, DestroyBasis.SCALE_DOWN, "autoscaler", now
            )
            self.live.pop(live.get("id"), None)
            record(
                self.db,
                "scale_down",
                "autoscaler",
                label,
                decision.reason,
                "ok",
                "linode",
            )
            reclaimed.append(label)
        return {"decision": decision.model_dump(), "reclaimed": reclaimed}

    def _live_for(self, spec):
        if spec.instance_id is not None and spec.instance_id in self.live:
            return self.live[spec.instance_id]
        for instance in self.live.values():
            if instance.get("label") == spec.label:
                return instance
        return None

    def _managed_specs(self):
        specs = []
        labels = set()
        if self.inventory is not None:
            for node in self.inventory.nodes:
                specs.append(self.resolve_node(node.label))
                labels.add(node.label)
        rows = self.db.execute(
            "select label from linode_nodes where state != 'deleted'"
        ).fetchall()
        for row in rows:
            if row["label"] in labels:
                continue
            try:
                specs.append(self.resolve_node(row["label"]))
            except HTTPException:
                continue
        return specs

    def _matched_live(self):
        pairs = []
        seen = set()
        for spec in self._managed_specs():
            live = self._live_for(spec)
            if live is None or live.get("id") in seen:
                continue
            seen.add(live.get("id"))
            pairs.append((spec, live))
        return pairs

    def _hourly_usd(self, instance):
        entry = self.types.get(instance.get("type")) or {}
        return float((entry.get("price") or {}).get("hourly") or 0)

    def spend_snapshot(self):
        if not self.configured:
            return None
        guardrails = self.guardrails
        pairs = self._matched_live()
        hourly = sum(self._hourly_usd(instance) for instance in self.live.values())
        protected = sum(
            1 for spec, live in pairs if protection_reasons(spec, live, guardrails)
        )
        return {
            "nodes": len(self.live),
            "managed_nodes": len(pairs),
            "protected_nodes": protected,
            "unmanaged_nodes": len(self.live) - len(pairs),
            "hourly_usd": round(hourly, 4),
            "hourly_limit": guardrails.hourly_limit,
            "max_nodes": guardrails.max_nodes,
            "last_sync_at": self.last_sync_at,
        }

    def unmanaged_instances(self):
        matched = {live.get("id") for _, live in self._matched_live()}
        result = []
        for instance_id, instance in self.live.items():
            if instance_id in matched:
                continue
            result.append(
                {
                    "id": instance_id,
                    "label": instance.get("label"),
                    "status": instance.get("status"),
                    "region": instance.get("region"),
                    "type": instance.get("type"),
                    "ipv4": list(instance.get("ipv4") or []),
                    "tags": list(instance.get("tags") or []),
                    "hourly_usd": self._hourly_usd(instance),
                }
            )
        return result

    async def close(self):
        if self.owns_api and self.api is not None:
            await self.api.aclose()

    def target_spec(self, label, profile=None, role=None, lifecycle=None):
        if self.inventory is None:
            raise KeyError(label)
        if self.inventory.find(label) is None and profile is None:
            raise KeyError(label)
        return self.inventory.resolve_target(label, profile, role, lifecycle)

    def inventory_specs(self):
        if self.inventory is None:
            return []
        return [
            self.inventory.resolve_node(node.label) for node in self.inventory.nodes
        ]

    def resolve_node(self, label):
        row = self.db.execute(
            "select * from linode_nodes where label=?", (label,)
        ).fetchone()
        if self.inventory is not None and self.inventory.find(label) is not None:
            spec = self.inventory.resolve_node(label)
        elif row is not None and row["spec_json"]:
            spec = ResolvedNodeSpec.model_validate_json(row["spec_json"])
        else:
            raise HTTPException(404, "unknown_node")
        if row is not None and row["state"] != "deleted":
            spec = spec.model_copy(
                update={
                    "instance_id": (
                        row["instance_id"]
                        if row["instance_id"] is not None
                        else spec.instance_id
                    ),
                    "host": row["host"] or spec.host,
                    "role": row["role"] or spec.role,
                    "lifecycle": row["lifecycle"] or spec.lifecycle,
                    "protected": bool(row["protected"]),
                }
            )
        return spec

    async def find_instance(self, spec):
        if self.api is None:
            return None
        if spec.instance_id is not None:
            return await self.api.get_instance(spec.instance_id)
        for instance in await self.api.list_instances():
            if instance.get("label") == spec.label:
                return instance
        return None

    def list_nodes(self):
        rows = {
            row["label"]: dict(row)
            for row in self.db.execute("select * from linode_nodes")
        }
        nodes = []
        inventory_labels = set()
        if self.inventory is not None:
            for node in self.inventory.nodes:
                spec = self.inventory.resolve_node(node.label)
                row = rows.get(node.label)
                inventory_labels.add(node.label)
                entry = {
                    "label": node.label,
                    "profile": spec.profile,
                    "role": spec.role,
                    "lifecycle": spec.lifecycle,
                    "protected": spec.protected,
                    "tags": list(spec.tags),
                    "instance_id": (
                        row["instance_id"]
                        if row is not None and row["instance_id"] is not None
                        else spec.instance_id
                    ),
                    "host": (row["host"] if row is not None and row["host"] else spec.host),
                    "state": row["state"] if row is not None else "declared",
                }
                if row is not None and row["state"] != "deleted":
                    entry["role"] = row["role"] or entry["role"]
                    entry["lifecycle"] = row["lifecycle"] or entry["lifecycle"]
                    entry["protected"] = bool(row["protected"])
                nodes.append(entry)
        for label, row in rows.items():
            if label in inventory_labels or row["state"] == "deleted":
                continue
            spec_json = {}
            if row["spec_json"]:
                try:
                    spec_json = json.loads(row["spec_json"])
                except ValueError:
                    spec_json = {}
            tags = (spec_json.get("instance") or {}).get("tags") or []
            nodes.append(
                {
                    "label": label,
                    "profile": row["profile"],
                    "role": row["role"],
                    "lifecycle": row["lifecycle"],
                    "protected": bool(row["protected"]),
                    "tags": list(tags),
                    "instance_id": row["instance_id"],
                    "host": row["host"],
                    "state": row["state"],
                }
            )
        return nodes

    def fleet_snapshot(self):
        nodes = []
        for entry in self.list_nodes():
            row = self.db.execute(
                "select updated_at,created_at,state from linode_nodes where label=?",
                (entry["label"],),
            ).fetchone()
            idle_since = None
            if row is not None and row["state"] == "active":
                idle_since = row["updated_at"] or row["created_at"]
            nodes.append(
                FleetNode(
                    label=entry["label"],
                    lifecycle=entry["lifecycle"] or "static",
                    role=entry["role"] or "worker",
                    protected=bool(entry["protected"]),
                    active_sessions=0,
                    idle_since=idle_since,
                )
            )
        return FleetSnapshot(nodes=nodes)

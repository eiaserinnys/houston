from pydantic import BaseModel, ConfigDict, Field


class ScaleDemand(BaseModel):
    model_config = ConfigDict(extra="forbid")
    queued: int = 0
    running: int = 0


class FleetNode(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str
    lifecycle: str = "static"
    role: str = "worker"
    protected: bool = False
    active_sessions: int = 0
    idle_since: float | None = None


class FleetSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nodes: list[FleetNode] = Field(default_factory=list)


class ScaleDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scale_up: int = 0
    reclaim: list[str] = Field(default_factory=list)
    profile: str | None = None
    reason: str = ""


class ThresholdScalePolicy:
    def __init__(self, config):
        self.config = config

    def _reclaimable(self, node, now):
        c = self.config
        return (
            node.lifecycle == "ephemeral"
            and not node.protected
            and node.role != "persistent"
            and node.active_sessions == 0
            and node.idle_since is not None
            and now - node.idle_since >= c.idle_reclaim_minutes * 60
        )

    def evaluate(self, demand: ScaleDemand, fleet: FleetSnapshot, now: float):
        c = self.config
        if not c.enabled:
            return ScaleDecision(reason="disabled")
        reclaim = [n.label for n in fleet.nodes if self._reclaimable(n, now)]
        ephemeral = sum(1 for n in fleet.nodes if n.lifecycle == "ephemeral")
        reasons = []
        scale_up = 0
        profile = None
        if (
            demand.queued >= c.scale_up_queue_threshold
            and c.default_ephemeral_profile
            and ephemeral < c.max_ephemeral_nodes
        ):
            scale_up = 1
            profile = c.default_ephemeral_profile
            reasons.append("queue_threshold")
        if reclaim:
            reasons.append("idle_reclaim")
        return ScaleDecision(
            scale_up=scale_up,
            reclaim=reclaim,
            profile=profile,
            reason="+".join(reasons) or "steady",
        )

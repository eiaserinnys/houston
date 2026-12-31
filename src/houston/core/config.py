import os
from typing import Literal

import yaml
from pydantic import BaseModel, Field, PositiveFloat, PositiveInt


class TokenEntry(BaseModel):
    name: str
    role: Literal["admin", "worker"]
    digest: str = Field(pattern="^[a-f0-9]{64}$")


class GuardrailConfig(BaseModel):
    max_pods: PositiveInt = 8
    pool_limit: PositiveInt = 8
    parallel: PositiveInt = 2
    hourly_limit: PositiveFloat = 1.5
    burn_limit: PositiveFloat = 6
    warning: float = 10
    floor: float = 5
    daily_warning: float = 25
    daily_limit: float = 50


class RunPodConfig(GuardrailConfig):
    template: dict
    hourly: PositiveFloat
    disk_hourly: float = Field(default=0, ge=0)
    lifetime: int = Field(default=10800, gt=300, le=10800)
    grace_sec: int = 300
    idle_ttl_minutes: PositiveInt = 25
    boot_seconds: PositiveInt = 600


class LinodeGuardrailConfig(BaseModel):
    max_nodes: PositiveInt = 8
    max_managed_nodes: PositiveInt = 6
    hourly_limit: PositiveFloat = 1.0
    per_node_hourly_limit: PositiveFloat = 0.25
    protected_tags: list[str] = Field(default_factory=lambda: ["persistent", "protected"])
    protected_ids: list[int] = Field(default_factory=list)
    protected_labels: list[str] = Field(default_factory=list)
    create_rate_10m: PositiveInt = 4
    create_rate_1h: PositiveInt = 8


class LinodeSSHConfig(BaseModel):
    user: str = "root"
    port: PositiveInt = 22
    key_path: str | None = None
    known_hosts_path: str | None = None
    strict_host_key_checking: str = "accept-new"
    connect_timeout: PositiveInt = 10


class LinodeAutoscalingConfig(BaseModel):
    enabled: bool = False
    max_ephemeral_nodes: int = Field(default=0, ge=0)
    idle_reclaim_minutes: PositiveInt = 30
    scale_up_queue_threshold: PositiveInt = 4
    default_ephemeral_profile: str | None = None


class LinodeConfig(BaseModel):
    inventory_path: str | None = None
    inventory: dict | None = None
    api_url: str = "https://api.linode.com/v4"
    token_env: str = "LINODE_TOKEN"
    guardrails: LinodeGuardrailConfig = Field(default_factory=LinodeGuardrailConfig)
    ssh: LinodeSSHConfig = Field(default_factory=LinodeSSHConfig)
    autoscaling: LinodeAutoscalingConfig = Field(default_factory=LinodeAutoscalingConfig)

    def model_post_init(self, _context):
        if os.environ.get("HOUSTON_LINODE_INVENTORY"):
            self.inventory_path = os.environ["HOUSTON_LINODE_INVENTORY"]
        if os.environ.get("LINODE_API_URL"):
            self.api_url = os.environ["LINODE_API_URL"]


class AlertConfig(BaseModel):
    webhook: str | None = None


class HoustonConfig(BaseModel):
    database: str
    runpod: RunPodConfig
    linode: LinodeConfig | None = None
    tokens: list[TokenEntry] = []
    alerts: AlertConfig = AlertConfig()
    interval: PositiveInt = 15


def load():
    with open(os.environ["HOUSTON_CONFIG"]) as f:
        return HoustonConfig.model_validate(yaml.safe_load(f))

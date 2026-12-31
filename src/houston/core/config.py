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


class AlertConfig(BaseModel):
    webhook: str | None = None


class HoustonConfig(BaseModel):
    database: str
    runpod: RunPodConfig
    tokens: list[TokenEntry] = []
    alerts: AlertConfig = AlertConfig()
    interval: PositiveInt = 15


def load():
    with open(os.environ["HOUSTON_CONFIG"]) as f:
        return HoustonConfig.model_validate(yaml.safe_load(f))

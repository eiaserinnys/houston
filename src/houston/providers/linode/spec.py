import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

_MEMORY_MAX_PATTERN = re.compile(r"[1-9][0-9]*[KMG]?")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class InstanceSpec(Strict):
    region: str
    type: str
    image: str
    backups_enabled: bool = False
    tags: list[str] = Field(default_factory=list)
    hourly_usd: float | None = None
    authorized_keys: list[str] | None = None


class OsSpec(Strict):
    user: str = "worker"
    group: str = "worker"
    packages: list[str] = Field(default_factory=list)
    swap_gb: float = Field(default=0, ge=0)
    tmpdir: str = "/var/tmp/worker"
    tmpfiles_path: str | None = None
    ipv4_prefer_unit: str = "ipv4-prefer.service"
    ipv4_prefer_description: str = (
        "Prefer IPv4 by blackholing selected IPv6 prefixes"
    )
    ufw_allowed_ports: list[str] = Field(default_factory=list)
    ipv6_unreachable_prefixes: list[str] = Field(default_factory=list)
    mask_tmp_mount: bool = True

    @property
    def resolved_tmpfiles_path(self):
        return self.tmpfiles_path or f"/etc/tmpfiles.d/{self.user}-tmp.conf"


class CgroupMemoryPolicy(Strict):
    oom_policy: str = "continue"
    memory_max: str | None = None
    memory_high: str | None = None
    memory_swap_max: str | None = None
    oom_group: bool = True


class IsolationPolicy(Strict):
    control_plane_oom_score_adj: int | None = None
    delegate_controllers: list[str] = Field(default_factory=list)
    delegate_subgroup: str | None = None
    workload_subgroup: str | None = None
    workload_memory_max: str | None = None
    workload_memory_max_env: str | None = None

    @model_validator(mode="after")
    def validate_workload(self):
        workload = (
            self.workload_subgroup,
            self.workload_memory_max,
            self.workload_memory_max_env,
        )
        present = [value is not None for value in workload]
        if any(present) and not all(present):
            raise ValueError(
                "workload_subgroup, workload_memory_max and "
                "workload_memory_max_env must be set together"
            )
        if self.workload_subgroup is not None and not self.delegate_subgroup:
            raise ValueError("workload settings require delegate_subgroup")
        if self.workload_memory_max is not None and not _MEMORY_MAX_PATTERN.fullmatch(
            self.workload_memory_max
        ):
            raise ValueError(
                "workload_memory_max must be a positive integer with an optional "
                "K, M or G unit"
            )
        return self


class SystemdSpec(Strict):
    service_name: str = "haniel.service"
    description: str = "Houston worker service"
    working_dir: str = "/home/worker/runner"
    exec_start: str = "/usr/bin/env runner"
    restart_sec: int | None = None
    environment: dict[str, str] = Field(default_factory=dict)
    drop_ins: dict[str, str] = Field(default_factory=dict)
    emit_isolation_dropin: bool = True
    cgroup: CgroupMemoryPolicy = Field(default_factory=CgroupMemoryPolicy)
    isolation: IsolationPolicy = Field(default_factory=IsolationPolicy)


class RuntimesSpec(Strict):
    python_version: str | None = None
    node_version: str | None = None
    pnpm_version: str | None = None
    python_venv_path: str | None = None
    python_pth_file: str | None = None
    python_pth_target: str | None = None
    python_packages: list[str] = Field(default_factory=list)
    extra_binaries: list[str] = Field(default_factory=list)


class FileCheckSpec(Strict):
    path: str
    kind: str = "file"
    mode: str | None = None
    target: str | None = None


class CronCheckSpec(Strict):
    user: str
    marker: str
    line: str


class ServicesSpec(Strict):
    required_env_keys: dict[str, list[str]] = Field(default_factory=dict)
    required_files: list[FileCheckSpec] = Field(default_factory=list)
    crontabs: list[CronCheckSpec] = Field(default_factory=list)
    runner_config_path: str | None = None
    required_runner_repos: list[str] = Field(default_factory=list)
    required_runner_services: list[str] = Field(default_factory=list)


class BindingsSpec(Strict):
    control_plane_url: str | None = None
    pairing_path: str | None = None
    agent_bindings: list[str] = Field(default_factory=list)
    mcp_bindings: dict[str, str] = Field(default_factory=dict)
    common_sync_paths: list[str] = Field(default_factory=list)
    max_concurrent: int | None = None


class HttpCheckSpec(Strict):
    url: str
    expect_status: int = 200
    expect_json: dict = Field(default_factory=dict)


class HealthchecksSpec(Strict):
    systemd_active: list[str] = Field(default_factory=list)
    http_local: list[HttpCheckSpec] = Field(default_factory=list)
    tcp_local: list[str] = Field(default_factory=list)
    routes_v6_unreachable: list[str] = Field(default_factory=list)


class NodeProfileSpec(Strict):
    instance: InstanceSpec
    os: OsSpec = Field(default_factory=OsSpec)
    systemd: SystemdSpec = Field(default_factory=SystemdSpec)
    runtimes: RuntimesSpec = Field(default_factory=RuntimesSpec)
    services: ServicesSpec = Field(default_factory=ServicesSpec)
    bindings: BindingsSpec = Field(default_factory=BindingsSpec)
    healthchecks: HealthchecksSpec = Field(default_factory=HealthchecksSpec)


class NodeSpec(Strict):
    label: str
    profile: str
    role: str = "worker"
    lifecycle: str = "static"
    protected: bool = False
    tags: list[str] = Field(default_factory=list)
    instance_id: int | None = None
    host: str | None = None
    ssh_alias: str | None = None
    ssh_enabled: bool | None = None
    overrides: dict = Field(default_factory=dict)


class ResolvedNodeSpec(NodeProfileSpec):
    label: str
    profile: str
    role: str = "worker"
    lifecycle: str = "static"
    protected: bool = False
    tags: list[str] = Field(default_factory=list)
    instance_id: int | None = None
    host: str | None = None
    ssh_alias: str | None = None
    ssh_enabled: bool = True


def deep_merge(base, override):
    if isinstance(base, dict) and isinstance(override, dict):
        merged = dict(base)
        for key, value in override.items():
            merged[key] = deep_merge(base[key], value) if key in base else value
        return merged
    return override


def dedupe(items):
    return list(dict.fromkeys(items))


class LinodeInventory(Strict):
    profiles: dict[str, NodeProfileSpec]
    nodes: list[NodeSpec] = Field(default_factory=list)

    def find(self, label):
        for node in self.nodes:
            if node.label == label:
                return node
        return None

    def resolve_node(self, label):
        node = self.find(label)
        if node is None:
            raise KeyError(label)
        profile = self.profiles[node.profile]
        merged = deep_merge(profile.model_dump(), node.overrides)
        resolved = NodeProfileSpec.model_validate(merged)
        tags = dedupe(resolved.instance.tags + node.tags)
        ssh_enabled = (
            node.ssh_enabled
            if node.ssh_enabled is not None
            else node.role != "persistent"
        )
        return ResolvedNodeSpec(
            **resolved.model_dump(),
            label=node.label,
            profile=node.profile,
            role=node.role,
            lifecycle=node.lifecycle,
            protected=node.protected,
            tags=tags,
            instance_id=node.instance_id,
            host=node.host,
            ssh_alias=node.ssh_alias,
            ssh_enabled=ssh_enabled,
        )

    def resolve_target(self, label, profile=None, role=None, lifecycle=None):
        node = self.find(label)
        if node is not None:
            spec = self.resolve_node(label)
            resolved_role = role or spec.role
            updates = {
                "role": resolved_role,
                "lifecycle": lifecycle or spec.lifecycle,
            }
            if role and node.ssh_enabled is None:
                updates["ssh_enabled"] = resolved_role != "persistent"
            return spec.model_copy(update=updates)
        if profile is None:
            raise KeyError(label)
        if profile not in self.profiles:
            raise KeyError(profile)
        base = self.profiles[profile]
        resolved_role = role or "worker"
        return ResolvedNodeSpec(
            **base.model_dump(),
            label=label,
            profile=profile,
            role=resolved_role,
            lifecycle=lifecycle or ("ephemeral" if resolved_role == "ephemeral" else "static"),
            protected=False,
            tags=dedupe(base.instance.tags),
            ssh_enabled=resolved_role != "persistent",
        )


def load_inventory(path):
    data = yaml.safe_load(Path(path).read_text())
    return LinodeInventory.model_validate(data)

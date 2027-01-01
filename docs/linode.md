# Linode provider

Houston manages Linode worker nodes from a declarative inventory. The provider
is configured through the `linode` block of the Houston config and stays in
standby when the block is absent.

## Configuration

`config.example.yaml` holds a full example. Key fields:

- `inventory_path` or inline `inventory`: path to the YAML inventory. The
  `HOUSTON_LINODE_INVENTORY` environment variable overrides the path.
- `api_url`: Linode API base URL (default `https://api.linode.com/v4`).
  `LINODE_API_URL` overrides it. The token is read from the variable named by
  `token_env` (default `LINODE_TOKEN`).
- `guardrails`: node counts, hourly cost limits, creation rate and protected
  node selectors.
- `ssh`: user, port, optional key and known-host paths for node bootstrap and
  snapshots.
- `autoscaling`: threshold policy settings for ephemeral nodes.

## Inventory

`linode-inventory.example.yaml` is a complete generic example. An inventory
holds named `profiles` and `nodes`. A node references a profile and may set
`overrides`; overrides are deep-merged over the profile so nested maps such as
`systemd.environment` keep sibling keys. Node tags combine instance tags and
node tags without duplicates. A node may set `ssh_enabled` explicitly; when it
is omitted, `role: persistent` nodes default to false and all other nodes
default to true. Nodes with SSH disabled are only inspected through the
Linode API: drift reports `ssh_checked: false`, and apply skips them without
opening an SSH connection.

Profiles describe:

- `instance`: region, type, image, backups, tags, optional hourly quote and
  optional `authorized_keys`.
- `os`: user, group, packages, swap size, tmpdir, optional `tmpfiles_path`
  (default `/etc/tmpfiles.d/{user}-tmp.conf`), `ipv4_prefer_unit` (default
  `ipv4-prefer.service`), `ipv4_prefer_description` (unit description text),
  ufw ports and IPv6 prefixes to blackhole for IPv4 preference. The IPv4
  preference unit sets an `ExecStop` route delete line for every prefix.
- `systemd`: service name, `description` (unit description, default
  `Houston worker service`), working directory, execute line, optional
  `restart_sec` (`RestartSec`), environment, custom drop-ins,
  `emit_isolation_dropin` (default true; set false for nodes whose cgroup
  limits live only in the main unit), cgroup memory policy and worker
  isolation policy. The main unit runs with the configured `os.user` and
  `os.group`. Isolation policy accepts `control_plane_oom_score_adj`
  (`OOMScoreAdjust`), `delegate_controllers` (`Delegate=`),
  `delegate_subgroup` (`DelegateSubgroup=`) and the workload trio
  `workload_subgroup`, `workload_memory_max` and `workload_memory_max_env`.
  The workload fields are set together and require `delegate_subgroup`;
  `workload_memory_max` is a positive integer with an optional `K`, `M` or
  `G` unit. The isolation drop-in passes the workload limit as
  `Environment=<workload_memory_max_env>=<workload_memory_max>` and the
  service creates its workload sibling cgroups under `workload_subgroup`.
- `runtimes`: Python, Node and pnpm versions, venv and pth paths, pip packages
  and required binaries.
- `services`: required env keys (checked by name only, values are never read),
  required files and symlinks, crontab entries and runner expectations.
- `bindings`: control plane URL, pairing path, agent and MCP bindings, common
  sync paths, concurrency.
- `healthchecks`: systemd units, local HTTP checks and local TCP checks.

`GET /v1/linode/plan` and `GET /v1/linode/nodes/{label}/render` show the
resolved node and its rendered bundle. The bundle contains `systemd_unit`,
`drop_ins`, `ipv4_prefer_unit`, `tmpfiles_conf`, `bootstrap_script` and
`control_plane_plan`. The bootstrap script is
idempotent and uses quoted arguments and fixed heredocs.

## Drift

`POST /v1/linode/drift` accepts `{"node": "..."}` and `skip_ssh` and is open to
worker tokens. Snapshots are read-only: they collect facts over SSH and never
change the node. Env files contribute key names only.

Severities:

- `safe_online`: tmpfiles, ufw state and rules, crontab entries, IPv6
  blackhole routes, tmp.mount mask, swap size and the IPv4 preference unit.
  These are applied without restarting the service. Swap only drifts when the
  declared size is above zero and the live swap is below it by more than
  0.25 GB; memory limits compare in bytes so `13.5G`, `13824M` and raw byte
  counts match. The IPv6 route snapshot parses `unreachable <prefix>` entries
  from `ip -6 route show`.
- `restart_required`: unit properties (OOMPolicy, memory limits, TMPDIR), OOM
  score adjustment, service drop-in content, loaded `DelegateControllers`
  (order-insensitive) and `DelegateSubgroup`, the service main process running
  in the delegate subgroup cgroup, the workload cgroup `memory.max` value (a
  missing directory counts as drift), the workload limit unit environment
  value and health check failures. Service drop-ins are applied only together
  with the main unit and a restart.
- `replace_required`: missing instance, region, type, tags, backups flag,
  runtimes, pth, required packages, env key names, files and runner repos.
  Python package detection accepts the import module name, a small standard
  distribution-to-module mapping, or an installed distribution.
  Runner repos and services pass when present in the runner config's `repos:`
  and `services:` sections or when the directory and systemd unit exist.
  Active workload detection walks the service cgroup and all nested cgroups,
  reading `cgroup.procs` in each; any process with `oom_score_adj` of at least
  100 marks the node active. When the service cgroup or its process lists
  cannot be read, the node is treated as active rather than idle. When the
  service control group is empty, the node is idle if `ActiveState` is
  non-empty and active if `ActiveState` is empty as well.

A stopped or missing instance reports only the API drift and skips SSH.

## Apply

`POST /v1/linode/apply` runs as admin. Fields: optional `node`, `dry_run`
(default true), required `reason`, `allow_restart`, `force` and `fail_fast`
(default true). With no node it walks the inventory in order.

Each node is snapshotted, the safe pieces and allowed restarts are written as
one script, and a fresh snapshot verifies health. A node with active workload
does not restart unless `allow_restart` is set and either the node is idle or
`force` is set; held restarts are reported as `skipped_busy`. Nodes without
`allow_restart` report `restart_not_allowed` and replace findings are left as
`replace_required`. Nodes with `ssh_enabled: false` are skipped as
`skipped_ssh_disabled` without running any SSH script. Failures stop the run
early by default and list the remaining node labels. Every node records an
audit event with action `apply` and outcome `dry_run`, `ok`, `skipped_busy`,
`skipped_ssh_disabled` or `failed`.

## Lifecycle

`POST /v1/linode/nodes/provision` creates a node and bootstraps it over SSH. It
accepts `label`, optional `profile`, `role` and `lifecycle`, `dry_run`
(default true), `rollback_on_failure` and `reason`. Dry runs return the
guardrail projection without calling the provider or SSH. When the image is
set, a one-time random `root_pass` is generated for the create payload and is
never returned, logged, audited or stored. Provision uses the
`Idempotency-Key` header over the shared operations table; the same key with a
different body returns 409. An SSH wait timeout reports stage `ssh_wait`.
Health verification also checks configured IPv6 unreachable prefixes
(`healthchecks.routes_v6_unreachable` and `os.ipv6_unreachable_prefixes`). On
bootstrap failure the new instance is deleted with basis `create_rollback`
unless rollback is disabled.

`POST /v1/linode/nodes/{label}/replace` creates a new node under `new_label`
(default `{label}-r{timestamp}`), snapshots the old node for active work and
either waits for drain (`status: drain_pending`) or, with `force_drain`,
offboards and deletes the old instance with basis `node_replaced`. Replace
also honours the Idempotency-Key header.

`POST /v1/linode/nodes/{label}/delete` requires `reason` and deletes through
the single destroyer with basis `admin_force`. Every deletion path records
intent and outcome through the shared audit table.

## Guardrails and protection

Each scheduler tick syncs the live instance and type snapshots when the
provider is configured. `GET /v1/linode/status` and `GET /v1/status` report a
spend snapshot with `nodes`, `managed_nodes`, `protected_nodes`,
`unmanaged_nodes`, `hourly_usd`, `hourly_limit`, `max_nodes` and
`last_sync_at`. `GET /v1/linode/nodes` lists declared nodes alongside
`unmanaged` instances seen only through the live API and `live_status`. When
Linode is not configured the tick is a no-op and the spend snapshot is null.

Guardrails check live node count (`max_nodes`), managed rows
(`max_managed_nodes`), per-node hourly price (`per_node_hourly_limit`), account
hourly burn (`hourly_limit`) and creation rate (`create_rate_10m`,
`create_rate_1h`). Denials are 409 for counts and 429 for cost and rate, and
are recorded in audit as `denied`.

Deletion protection triggers for nodes with `protected: true`, role
`persistent`, protected tags on the live or declared tags, protected instance
ids and protected labels. Instance id and label checks cover both the declared
spec and the live API instance. Protected deletion returns 403
`protected_node` with the list of reasons and an audit record. There is no
bypass flag.

## Autoscaling

`POST /v1/linode/scale/evaluate` accepts `demand` (`queued`, `running`) and
optional `nodes` (the managed fleet snapshot). It returns the policy decision:
how many ephemeral nodes to add, a reclaim list and the profile to use.
`POST /v1/linode/scale/execute` defaults to `dry_run: true`, returning the
decision and planned actions without provider calls or deletions and recording
an audit event with outcome `dry_run`. With `dry_run: false` it applies the
decision, creating ephemeral nodes with profile `default_ephemeral_profile` and
deleting reclaimed ephemeral nodes with basis `idle_reclaim`. The CLI
`linode scale-execute` follows the same `--dry-run` / `--no-dry-run` default.
When autoscaling is enabled, scheduler ticks that are not observation ticks
reclaim idle ephemeral nodes through the same destroyer with actor
`autoscaler`.

`ThresholdScalePolicy` only acts when `enabled` is true. It reclaims ephemeral
nodes that are not protected, are not persistent, have no active sessions and
have been idle for `idle_reclaim_minutes`. It scales up by one node when
`queued` reaches `scale_up_queue_threshold`, a profile is configured and the
current ephemeral count is below `max_ephemeral_nodes`.

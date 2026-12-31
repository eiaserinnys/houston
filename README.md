# Houston

Single-process RunPod lease manager. Python 3.11+ for the server.
Copy config.example.yaml to config.yaml and supply the launch template, conservative hourly quote and disk rate. Export the server settings from .env.example with the RunPod REST v2 base URL (`RUNPOD_URL=https://api.runpod.io/v2/`) and key. Use a private, persistent database location. Bind locally behind a TLS proxy.

```sh
pip install -e '.[dev]'
houston token create worker-1 --role worker
houston serve --host 127.0.0.1 --port 8000
```

On workers copy only the package initializer, client.py and cli.py into a houston directory on the Python 3.10+ import path. Set HOUSTON_URL and HOUSTON_TOKEN or store url and token in ~/.config/houston/client.json with owner-only permissions.

```sh
python -m houston.cli runpod acquire --wait 120
python -m houston.cli runpod status POD_ID
python -m houston.cli runpod ssh-ready POD_ID
python -m houston.cli runpod renew POD_ID
python -m houston.cli runpod release POD_ID
```

Report readiness only after connecting. Use a unique key per acquisition and reuse it for transport retries. Local token create prints the only plaintext copy. Use token list and token revoke NAME locally. Workers can read audit history. Cleanup and forced deletion require admin access. See [architecture](docs/architecture.md).

## GPU assignment and quarantine

`acquire`, `status`, `list` and `pool-status` distinguish the first choice
(`requested_gpu`) from the assigned model (`actual_gpu`). The provider ID
(`gpu`) remains available for matching. After connecting, the lease owner
can POST `{"actual_gpu":"GPU-B"}` to `/v1/runpod/leases/{lease_id}/ssh-ready`
to record the measured model. The caller's hourly limit covers compute.
Server limits and reported hourly cost include disk.

```python
lease = client.acquire(gpu="GPU-A", gpu_fallbacks=["GPU-B"])
client.quarantine_pod(lease["pod_id"], reason="driver failure")
```

`client.report_unhealthy` is an alias. Workers can quarantine their leased
pods or idle pods. Only admins can report another worker's leased pod.
Quarantine blocks reuse immediately. The reaper collects idle pods after
the report and busy pool pods after release.

```sh
houston runpod quarantine "$POD_ID" --reason "driver failure"
```

## Linode nodes

The Linode provider manages declared worker nodes from an inventory file
(`linode.inventory_path` or `HOUSTON_LINODE_INVENTORY`). Copy
`linode-inventory.example.yaml` to `linode-inventory.yaml` and adapt the
profiles and nodes. Set `LINODE_TOKEN` in the environment. When the `linode`
block is absent the provider stays in standby and all read routes return empty
results.

```sh
houston linode status
houston linode list
houston linode plan
houston linode render worker-01
houston linode drift --skip-ssh
houston linode apply --reason "nightly" --dry-run
houston linode apply --reason "repair" --no-dry-run
houston linode provision worker-01 --no-dry-run --key create-1
houston linode replace worker-01 --new-label worker-01-new --no-dry-run --key replace-1
houston linode delete worker-01 --reason "retired"
houston linode scale-eval --queued 4
houston linode scale-execute --queued 4 --dry-run
houston linode scale-execute --queued 4 --no-dry-run --reason grow
```

See [Linode provider](docs/linode.md) for inventory schema, drift severity,
guardrails and autoscaling.

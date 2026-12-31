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

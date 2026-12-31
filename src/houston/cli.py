import argparse
import json
import secrets

from .client import HoustonClient


def main(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="cmd", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--host", required=True)
    serve.add_argument("--port", type=int, required=True)
    token = commands.add_parser("token").add_subparsers(dest="op", required=True)
    for name in ["list", "gen", "create", "revoke"]:
        p = token.add_parser(name)
        if name in ("create", "revoke"):
            p.add_argument("name")
        if name == "create":
            p.add_argument("--role", choices=["admin", "worker"], required=True)
    commands.add_parser("status")
    audit = commands.add_parser("audit")
    for field in ("provider", "actor", "action", "resource_id", "since", "limit"):
        audit.add_argument("--" + field)
    run = commands.add_parser("runpod").add_subparsers(dest="op", required=True)
    quarantine = run.add_parser("quarantine")
    quarantine.add_argument("pod_id")
    quarantine.add_argument("--reason", required=True)
    reads = ["status", "list", "pool-status", "balance", "estimate", "verify-zero"]
    for name in reads + [
        "acquire",
        "renew",
        "release",
        "ssh-ready",
        "create",
        "delete",
        "cleanup",
    ]:
        p = run.add_parser(name)
        if name in ["status", "renew", "release", "ssh-ready", "delete"]:
            p.add_argument("pod_id")
        if name in ["create", "acquire", "renew", "estimate"]:
            p.add_argument("--minutes", type=int)
        if name in ["acquire", "create"]:
            p.add_argument("--pool")
            p.add_argument("--key")
            for flag in ("gpu", "image", "holder", "ssh-public-key"):
                p.add_argument("--" + flag)
            for flag in ("disk-gb", "idle-ttl-minutes", "max-lifetime-minutes"):
                p.add_argument("--" + flag, type=int)
            p.add_argument("--hourly-usd", type=float)
            p.add_argument("--gpu-fallbacks", type=lambda s: s.split(","))
            p.add_argument("--dry-run", action="store_true")
        if name in ("release", "renew", "ssh-ready", "delete"):
            p.add_argument("--lease-id")
        if name == "acquire":
            p.add_argument("--wait", type=int)
        if name == "release":
            p.add_argument("--terminate", action="store_true")
        if name == "cleanup":
            p.add_argument("--pod-id")
            p.add_argument("--all", action="store_true")
    args = vars(parser.parse_args(argv))
    cmd = args.pop("cmd")
    op = args.pop("op", None)
    data = {k: v for k, v in args.items() if v is not None}
    if cmd == "serve":
        import uvicorn

        return uvicorn.run("houston.app:create_app", factory=True, workers=1, **data)
    if cmd == "token":
        if op == "gen":
            result = secrets.token_urlsafe(32)
        else:
            from .core import auth, config, db

            conn = db.connect(config.load().database)
            result = {"create": auth.issue, "list": auth.tokens, "revoke": auth.revoke}[
                op
            ](conn, **data)
            conn.close()
    else:
        c = HoustonClient()
        if cmd != "runpod":
            result = c.get(cmd, **data)
        elif op == "quarantine":
            result = c.quarantine_pod(**data)
        elif op in reads:
            result = c.get("runpod/" + op, **data)
        elif op == "acquire":
            result = c.acquire(**data)
        else:
            result = c.request("runpod/" + op, data, data.pop("key", None))
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

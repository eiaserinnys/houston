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
    linode = commands.add_parser("linode").add_subparsers(dest="op", required=True)
    linode.add_parser("status")
    linode.add_parser("list")
    lplan = linode.add_parser("plan")
    lplan.add_argument("--node")
    lrender = linode.add_parser("render")
    lrender.add_argument("label")
    ldrift = linode.add_parser("drift")
    ldrift.add_argument("--node")
    ldrift.add_argument("--skip-ssh", action="store_true")
    lapply = linode.add_parser("apply")
    lapply.add_argument("--node")
    lapply.add_argument("--reason", required=True)
    lapply.add_argument(
        "--dry-run", action=argparse.BooleanOptionalAction, default=True
    )
    lapply.add_argument("--allow-restart", action="store_true")
    lapply.add_argument("--force", action="store_true")
    lapply.add_argument("--fail-fast", action=argparse.BooleanOptionalAction, default=True)
    lprovision = linode.add_parser("provision")
    lprovision.add_argument("label")
    lprovision.add_argument("--profile")
    lprovision.add_argument("--role")
    lprovision.add_argument("--lifecycle")
    lprovision.add_argument("--key")
    lprovision.add_argument("--reason")
    lprovision.add_argument(
        "--dry-run", action=argparse.BooleanOptionalAction, default=True
    )
    lprovision.add_argument(
        "--rollback-on-failure", action=argparse.BooleanOptionalAction, default=True
    )
    lreplace = linode.add_parser("replace")
    lreplace.add_argument("label")
    lreplace.add_argument("--new-label")
    lreplace.add_argument("--key")
    lreplace.add_argument("--reason")
    lreplace.add_argument("--force-drain", action="store_true")
    lreplace.add_argument(
        "--dry-run", action=argparse.BooleanOptionalAction, default=True
    )
    lreplace.add_argument(
        "--rollback-on-failure", action=argparse.BooleanOptionalAction, default=True
    )
    ldelete = linode.add_parser("delete")
    ldelete.add_argument("label")
    ldelete.add_argument("--reason", default="requested")
    lscale_eval = linode.add_parser("scale-eval")
    lscale_eval.add_argument("--queued", type=int, default=0)
    lscale_eval.add_argument("--running", type=int, default=0)
    lscale_eval.add_argument("--nodes", type=json.loads)
    lscale = linode.add_parser("scale-execute")
    lscale.add_argument("--queued", type=int, default=0)
    lscale.add_argument("--running", type=int, default=0)
    lscale.add_argument("--nodes", type=json.loads)
    lscale.add_argument("--reason", default="autoscale")
    lscale.add_argument(
        "--dry-run", action=argparse.BooleanOptionalAction, default=True
    )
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
        if cmd == "linode":
            if op == "status":
                result = c.linode_status()
            elif op == "list":
                result = c.linode_nodes()
            elif op == "plan":
                result = c.linode_plan(data.get("node"))
            elif op == "render":
                result = c.linode_render(data.pop("label"))
            elif op == "drift":
                result = c.linode_drift(
                    node=data.pop("node", None),
                    skip_ssh=data.pop("skip_ssh", False),
                )
            elif op == "apply":
                result = c.linode_apply(data)
            elif op == "provision":
                key = data.pop("key", None)
                result = c.linode_provision(data, key)
            elif op == "replace":
                label = data.pop("label")
                key = data.pop("key", None)
                result = c.linode_replace(label, data, key)
            elif op == "delete":
                label = data.pop("label")
                result = c.linode_delete(label, data.get("reason", "requested"))
            elif op == "scale-eval":
                demand = {
                    "queued": data.pop("queued", 0),
                    "running": data.pop("running", 0),
                }
                result = c.linode_scale_evaluate(demand, data.pop("nodes", None))
            else:
                demand = {
                    "queued": data.pop("queued", 0),
                    "running": data.pop("running", 0),
                }
                result = c.linode_scale_execute(
                    demand,
                    data.pop("reason", "autoscale"),
                    data.pop("nodes", None),
                    dry_run=data.pop("dry_run", True),
                )
        elif cmd != "runpod":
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

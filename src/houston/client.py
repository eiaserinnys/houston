import json
import os
import random
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class HoustonAPIError(Exception):
    def __init__(self, status, body):
        self.status = status
        self.body = body
        super().__init__(status, body)


class HoustonClient:
    def __init__(self, url=None, token=None):
        file = Path.home() / ".config/houston/client.json"
        cfg = json.loads(file.read_text()) if file.exists() else {}
        self.url = (url or os.getenv("HOUSTON_URL") or cfg["url"]).rstrip("/")
        self.token = token or os.getenv("HOUSTON_TOKEN") or cfg["token"]

    def send(self, req):
        try:
            timeout = 600 if req.full_url == self.url + "/v1/linode/apply" else 45
            with urlopen(req, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as e:
            raw = e.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"detail": raw}
            raise HoustonAPIError(e.code, body) from e

    def request(self, path, data=None, key=None):
        headers = {
            "Authorization": "Bearer " + self.token,
            "Content-Type": "application/json",
            "X-Houston-Client-Version": "0.1.0",
        }
        if key:
            headers["Idempotency-Key"] = key
        return self.send(
            Request(
                self.url + "/v1/" + path,
                None if data is None else json.dumps(data).encode(),
                headers,
            )
        )

    def get(self, path, **query):
        return self.request(path + ("?" + urlencode(query) if query else ""))

    def acquire(self, wait=0, key=None, **data):
        key = key or uuid.uuid4().hex
        end = time.monotonic() + wait
        while True:
            try:
                return self.request("runpod/acquire", data, key)
            except HoustonAPIError as e:
                if e.status != 409 or not (
                    e.body.get("retryable") or e.body.get("detail") == "in_progress"
                ):
                    raise
                delay = e.body.get("retry_after_sec", 5) + random.random()
                if time.monotonic() + delay > end:
                    raise
                time.sleep(delay)

    def quarantine_pod(self, pod_id, reason, lease_id=None):
        return self.request(
            f"runpod/pods/{pod_id}/quarantine", {"reason": reason, "lease_id": lease_id}
        )

    report_unhealthy = quarantine_pod

    def linode_status(self):
        return self.get("linode/status")

    def linode_nodes(self):
        return self.get("linode/nodes")

    def linode_plan(self, node=None):
        return self.get("linode/plan", **({"node": node} if node else {}))

    def linode_render(self, label):
        return self.get(f"linode/nodes/{quote(label, safe='')}/render")

    def linode_drift(self, node=None, skip_ssh=False):
        body = {"skip_ssh": skip_ssh}
        if node:
            body["node"] = node
        return self.request("linode/drift", body)

    def linode_apply(self, data, key=None):
        return self.request("linode/apply", data, key)

    def linode_provision(self, data, key=None):
        return self.request("linode/nodes/provision", data, key)

    def linode_replace(self, label, data, key=None):
        return self.request(
            f"linode/nodes/{quote(label, safe='')}/replace", data, key
        )

    def linode_delete(self, label, reason="requested"):
        return self.request(
            f"linode/nodes/{quote(label, safe='')}/delete", {"reason": reason}
        )

    def linode_scale_evaluate(self, demand, nodes=None):
        body = {"demand": demand}
        if nodes is not None:
            body["nodes"] = nodes
        return self.request("linode/scale/evaluate", body)

    def linode_scale_execute(
        self, demand, reason="autoscale", nodes=None, dry_run=True
    ):
        body = {"demand": demand, "reason": reason, "dry_run": dry_run}
        if nodes is not None:
            body["nodes"] = nodes
        return self.request("linode/scale/execute", body)

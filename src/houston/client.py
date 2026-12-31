import json
import os
import random
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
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
            with urlopen(req, timeout=45) as response:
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

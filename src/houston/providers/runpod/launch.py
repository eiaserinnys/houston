import logging

import httpx
from fastapi import HTTPException

from .billing import gpu_rate


def log_provider_error(error):
    logger = logging.getLogger(__name__)
    if not isinstance(error, httpx.HTTPStatusError):
        logger.warning("RunPod request failed: %s", type(error).__name__)
        return
    body = " ".join(error.response.text.split())
    token = error.request.headers.get("Authorization", "").removeprefix("Bearer ")
    if (token and token in body) or any(
        field in body.lower()
        for field in ("authorization", "bearer ", "api_key", "apikey", "api-key")
    ):
        logger.warning("RunPod HTTP %s, sensitive response", error.response.status_code)
    else:
        logger.warning("RunPod HTTP %s: %s", error.response.status_code, body[:300])


def normalize(image):
    if not image:
        return None
    return (
        image.strip()
        .removeprefix("docker.io/")
        .removeprefix("library/")
        .removesuffix(":latest")
    )


def classify(error):
    status = (
        error.response.status_code if isinstance(error, httpx.HTTPStatusError) else 0
    )
    if status == 503 or (
        status == 400
        and any(
            x in error.response.text.lower()
            for x in ("no instances", "available", "capacity", "out of stock")
        )
    ):
        return "gpu_unavailable", 503
    if status == 409:
        return "account_limit", 409
    return "provider_error", 400 if status == 400 else 502


def rejected(kind, status, attempts):
    retry = kind != "provider_error"
    body = {
        "detail": kind,
        "failure_kind": kind,
        "retryable": retry,
        "gpu_attempts": attempts,
    }
    if retry:
        body["retry_after_sec"] = 5
    return HTTPException(status, body)


class Launch:
    def __init__(self, c, args):
        self.template = c.template | {"startSsh": True}
        default = self.template.get("gpu", {}).get("id")
        choices = ([args.gpu] if args.gpu else []) + args.gpu_fallbacks
        self.candidates = list(dict.fromkeys(choices or ([default] if default else [])))
        self.requested = self.candidates[0] if self.candidates else None
        if args.image:
            self.template["image"] = args.image
        if args.disk_gb:
            self.template["disk"] = args.disk_gb
        if args.ssh_public_key:
            self.template["env"] = self.template.get("env", {}) | {
                "PUBLIC_KEY": args.ssh_public_key
            }
        self.image = self.template.get("image")
        self.disk = self.template.get("disk")
        self.public_key = self.template.get("env", {}).get("PUBLIC_KEY")
        self.cap = args.hourly_usd
        self.config = c
        self.ttl = args.idle_ttl_minutes or c.idle_ttl_minutes
        self.lifetime = (
            min(c.lifetime, args.max_lifetime_minutes * 60)
            if args.max_lifetime_minutes
            else c.lifetime
        )

    def affordable(self, snap, price):
        return price <= self.config.hourly_limit and (
            self.cap is None or gpu_rate(snap, self.config) <= self.cap
        )

    def matches(self, row, snap):
        return (
            normalize(row["image"]) == normalize(self.image)
            and (not self.candidates or row["gpu"] in self.candidates)
            and self.affordable(snap, row["rate"])
            and bool(self.public_key)
            and self.public_key == (snap.get("env") or {}).get("PUBLIC_KEY")
            and (not self.disk or (row["disk_gb"] or 0) >= self.disk)
        )

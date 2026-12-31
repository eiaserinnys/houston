import httpx
from fastapi import HTTPException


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
        self.template = c.template.copy()
        self.candidates = list(
            dict.fromkeys(
                ([args.gpu] if args.gpu else []) + args.gpu_fallbacks
                or self.template.get("gpuTypeIds", [])
            )
        )
        self.image = args.image or self.template.get(
            "imageName", self.template.get("image")
        )
        self.disk = args.disk_gb or self.template.get("containerDiskInGb")
        self.cap = min(args.hourly_usd or c.hourly_limit, c.hourly_limit)
        self.ttl = args.idle_ttl_minutes or c.idle_ttl_minutes
        self.lifetime = (
            min(c.lifetime, args.max_lifetime_minutes * 60)
            if args.max_lifetime_minutes
            else c.lifetime
        )
        if args.image:
            self.template.pop("image", None)
            self.template["imageName"] = args.image
        if args.disk_gb:
            self.template["containerDiskInGb"] = args.disk_gb
        if args.ssh_public_key:
            self.template["env"] = self.template.get("env", {}) | {
                "PUBLIC_KEY": args.ssh_public_key
            }

    def matches(self, row):
        return (
            normalize(row["image"]) == normalize(self.image)
            and (not self.candidates or row["gpu"] in self.candidates)
            and row["rate"] <= self.cap
            and (not self.disk or (row["disk_gb"] or 0) >= self.disk)
        )

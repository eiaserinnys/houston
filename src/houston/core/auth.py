import hashlib
import secrets
import uuid
from dataclasses import dataclass

from fastapi import HTTPException, Request

from .audit import record


@dataclass
class Principal:
    token_id: str
    name: str
    role: str
    enabled: bool


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def seed(db, entries):
    for e in entries:
        db.execute(
            "insert into api_tokens values(?,?,?,?,1) on conflict(name) do update set digest=excluded.digest,role=excluded.role",
            (uuid.uuid4().hex, e.name, e.role, e.digest),
        )


def issue(db, name, role):
    token = secrets.token_urlsafe(32)
    db.execute(
        "insert into api_tokens values(?,?,?,?,1)",
        (uuid.uuid4().hex, name, role, digest(token)),
    )
    return token


def revoke(db, name):
    db.execute("update api_tokens set enabled=0 where name=?", (name,))


def tokens(db):
    return [
        dict(r) for r in db.execute("select token_id,name,role,enabled from api_tokens")
    ]


async def worker(request: Request):
    db = request.app.state.pool.db
    header = request.headers.get("authorization", "")
    if header.startswith("Bearer "):
        hashed = digest(header[7:])
        for r in db.execute("select * from api_tokens where enabled=1"):
            if secrets.compare_digest(hashed, r["digest"]):
                return Principal(**{k: r[k] for k in Principal.__annotations__})
    record(
        db,
        request.url.path,
        "anonymous",
        reason="unauthorized",
        outcome="denied",
        provider="core",
    )
    raise HTTPException(401, "unauthorized")


async def admin(request: Request):
    user = await worker(request)
    if user.role != "admin":
        record(
            request.app.state.pool.db,
            request.url.path,
            user.name,
            reason="forbidden",
            outcome="denied",
            provider="core",
        )
        raise HTTPException(403, "forbidden")
    return user

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from houston.app import create_app
from houston.core.auth import issue
from houston.core.config import HoustonConfig


class Fake:
    balance = 100
    spend = 0

    def __init__(self):
        self.pods = {}
        self.deleted = []
        self.count = 0

    async def billing(self):
        return self.balance, self.spend

    async def list(self):
        return list(self.pods.values())

    async def get(self, id):
        return self.pods.get(id)

    async def create(self, data):
        self.count += 1
        await asyncio.sleep(0.03)
        id = data["name"]
        self.pods[id] = dict(data, id=id, costPerHr=1)
        return self.pods[id]

    async def delete_pod(self, id):
        self.deleted.append(id)
        self.pods.pop(id)


@pytest.fixture
def api(tmp_path):
    f = Fake()
    app = create_app(
        HoustonConfig(
            database=str(tmp_path / "test.db"),
            runpod={
                "template": {
                    "gpu": {"count": 1, "id": "base"},
                    "env": {"PUBLIC_KEY": "key-a"},
                },
                "hourly": 1,
            },
        ),
        f,
    )
    with TestClient(app) as c:
        c.pool = app.state.pool
        c.f = f
        c.tokens = {
            k: issue(c.pool.db, k, "admin" if k == "admin" else "worker")
            for k in ("admin", "worker", "other")
        }

        def call(action, user="worker", key=None, **data):
            headers = {"Authorization": "Bearer " + c.tokens[user]}
            if key:
                headers["Idempotency-Key"] = key
            return c.post("/v1/runpod/" + action, json=data, headers=headers)

        c.call = call
        c.now = time.time()
        c.tick = lambda t: c.portal.call(c.pool.tick, t, False)
        yield c

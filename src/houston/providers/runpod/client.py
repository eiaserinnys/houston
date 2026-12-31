import os
from datetime import UTC, datetime, timedelta

import httpx


class RunPod:
    def __init__(self):
        self.http = httpx.AsyncClient(
            base_url=os.environ["RUNPOD_URL"],
            headers={"Authorization": "Bearer " + os.environ["RUNPOD_API_KEY"]},
            timeout=30,
        )

    async def read(self, path, **params):
        return (await self.http.get(path, params=params)).raise_for_status().json()

    async def billing(self):
        balance = await self.read("billing/balance")
        end = datetime.now(UTC)
        start = end - timedelta(days=1)
        usage = await self.read(
            "billing/pods",
            startTime=start.isoformat(),
            endTime=end.isoformat(),
            bucketSize="hour",
        )
        return float(balance["balanceAmount"]), float(
            usage["metadata"]["totals"]["totalAmount"]
        )

    async def catalog(self):
        return await self.read("catalog/datacenters")

    async def list(self):
        rows = await self.read("pods")
        return rows if isinstance(rows, list) else rows["pods"]

    async def get(self, id):
        r = await self.http.get("pods/" + id)
        return None if r.status_code == 404 else r.raise_for_status().json()

    async def create(self, data):
        return (await self.http.post("pods", json=data)).raise_for_status().json()

    async def delete_pod(self, id):
        r = await self.http.delete("pods/" + id)
        if r.status_code != 404:
            r.raise_for_status()

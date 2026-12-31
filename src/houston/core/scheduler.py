import asyncio
import logging
import time

from .alerts import alert


class Scheduler:
    def __init__(self, providers, db, config):
        self.providers = providers
        self.db = db
        self.config = config
        self.last = None

    async def step(self, now):
        jump = (
            self.last is not None and abs(now - self.last - self.config.interval) > 300
        )
        if jump:
            alert(self.db, "clock", 1, now, self.config.alerts.webhook)
        observe = self.last is None or jump
        self.last = now
        for p in self.providers:
            try:
                await p.reconcile_tick(observe)
            except Exception:
                logging.getLogger(__name__).exception("Failed tick %s", p.name)

    async def run(self):
        while True:
            await asyncio.sleep(self.config.interval)
            await self.step(time.time())

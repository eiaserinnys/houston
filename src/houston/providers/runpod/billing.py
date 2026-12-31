import itertools

from ...core.alerts import alert


def gpu_rate(p, c):
    return float(p.get("cost", p.get("costPerHr", c.hourly)))


def rate(p, c):
    return gpu_rate(p, c) + float(p.get("diskCostPerHr", c.disk_hourly))


class Billing:
    cached = None

    def __init__(self, pool):
        self.pool = pool
        self.snapshot = {}

    async def refresh(self, now, pods):
        p = self.pool
        c = p.cfg
        if self.cached is not None and 0 <= now - self.cached < (
            15 if self.snapshot["balance"] < c.warning else 60
        ):
            burn = sum(p.remote.values())
            self.snapshot.update(
                active_burn_per_hr=burn,
                runway_hours=self.snapshot["balance"] / burn if burn else None,
            )
            return
        balance, spend = await p.api.billing()
        burn = sum(rate(x, c) for x in pods)
        self.snapshot = {
            "balance": balance,
            "spend_24h": spend,
            "active_burn_per_hr": burn,
            "runway_hours": balance / burn if burn else None,
        }
        self.cached = now
        db = p.db
        rows = db.execute(
            "select * from billing_snapshots where at<=? order by at desc limit 1",
            (now - 900,),
        ).fetchone()
        db.execute(
            "insert or replace into billing_snapshots values(?,?,?)",
            (now, balance, burn),
        )
        if rows:
            samples = db.execute(
                "select * from billing_snapshots where at between ? and ? order by at",
                (rows["at"], now),
            ).fetchall()
            pairs = list(itertools.pairwise(samples))
            estimate = sum(b["burn"] * (b["at"] - a["at"]) / 3600 for a, b in pairs)
            drop = rows["balance"] - balance
            drift = (
                all(a["balance"] >= b["balance"] for a, b in pairs)
                and abs(drop - estimate) > 0.3 * estimate
            )
            alert(db, "drift", int(drift), now, p.url)
        for key, value, warn, critical in [
            ("balance", balance, c.warning, c.floor),
            ("daily", spend, c.daily_warning, c.daily_limit),
            ("burn", burn, c.burn_limit, c.burn_limit),
        ]:
            low = key == "balance"
            severity = (
                int(value < warn) + int(value < critical)
                if low
                else int(value >= warn) + int(value >= critical)
            )
            if severity or (value >= warn * 1.2 if low else value <= warn / 1.2):
                alert(db, key, severity, now, p.url)

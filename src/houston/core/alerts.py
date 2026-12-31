import asyncio
import logging

import httpx


async def notify(url, key, severity):
    try:
        async with httpx.AsyncClient() as c:
            (
                await c.post(url, json={"key": key, "severity": severity})
            ).raise_for_status()
    except httpx.HTTPError:
        logging.getLogger(__name__).warning("Webhook failed for %s", key)


def alert(db, key, severity, now, url=None):
    row = db.execute("select * from alert_states where alert_key=?", (key,)).fetchone()
    if (
        severity
        and row
        and row["active"]
        and row["severity"] >= severity
        and now - row["last_fired_at"] < 21600
    ):
        return False
    db.execute(
        "insert or replace into alert_states values(?,?,?,?)",
        (key, severity, now, int(bool(severity))),
    )
    if severity:
        logging.getLogger(__name__).warning("%s severity %s", key, severity)
        if url:
            asyncio.create_task(notify(url, key, severity))
    return bool(severity)

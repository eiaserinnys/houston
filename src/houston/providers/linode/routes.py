from fastapi import Depends

from ...core.auth import worker


def register(app):
    @app.get("/v1/linode/status")
    async def status(user=Depends(worker)):
        return {
            "provider": "linode",
            "phase": 2,
            "status": "planned",
            "capabilities": ["plan", "apply", "drift"],
        }

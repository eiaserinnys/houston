from .routes import register


class Linode:
    name = "linode"
    register_routes = staticmethod(register)

    async def reconcile_tick(self, observe_only):
        pass

    def spend_snapshot(self):
        return None

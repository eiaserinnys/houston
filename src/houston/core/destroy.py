from dataclasses import dataclass
from enum import StrEnum

from .audit import record


class DestroyBasis(StrEnum):
    TERMINAL = "provider_terminal"
    STOP = "stop_at_passed"
    EXPIRED = "lease_expired"
    IDLE = "idle_expired"
    SLOT = "slot_evict_idle"
    MAX = "max_lifetime"
    BOOT = "boot_deadline"
    OWNER = "owner_terminated"
    ROLLBACK = "create_rollback"
    FORCE = "admin_force"
    REPLACED = "node_replaced"
    SCALE_DOWN = "idle_reclaim"


@dataclass(frozen=True)
class DestroyProof:
    resource: str
    basis: DestroyBasis
    actor: str

    def authorize(self, db, provider):
        record(
            db,
            "delete",
            self.actor,
            self.resource,
            DestroyBasis(self.basis).value,
            "intent",
            provider,
        )

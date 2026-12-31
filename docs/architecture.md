# Architecture

One event loop owns a WAL ledger. A short immediate transaction claims an idle pod or reserves capacity and an operation key. Remote calls run outside transactions. Ambiguous create failures retain the reservation and operation to prevent duplicate spending. After 90 seconds a successful inventory sweep releases stale reservations and rolls back exact name matches through the reaper. Unknown resources consume capacity and stay unmanaged.

Only the reaper submits deletion after recording intent. Terminal status, stop time plus a minute, idle or lease expiration, maximum age and unobserved boot timeout are automatic grounds. Expired leases stay exclusive through restart grace and never return to idle automatically. Explicit owner termination, admin action and creation rollback are separate decisions. The first cycle and clock jumps suppress automatic destruction.

Configure a conservative launch rate. Billing uses provider hourly buckets and may include the start bucket in full. Set an optional alerts.webhook to receive JSON key and severity. Bootstrap tokens use name, role and SHA-256 digest. Revocation survives restart.

Phase two registers a Linode provider with its own desired state tables, plan and drift comparison, explicit apply route and reconciliation tick. It shares principals, audit, destruction proof and billing infrastructure. The status route advertises planned capabilities only.

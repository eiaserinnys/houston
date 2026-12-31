# Architecture

One event loop owns a WAL ledger. A short immediate transaction claims an idle pod or reserves capacity and an operation key. Remote calls run outside transactions. Ambiguous create failures retain the reservation and operation to prevent duplicate spending. After 90 seconds a successful inventory sweep releases stale reservations and rolls back exact name matches through the reaper. Unknown resources consume capacity and stay unmanaged.

Only the reaper submits deletion after recording intent. Terminal status, stop time plus a minute, idle or lease expiration, maximum age and unobserved boot timeout are automatic grounds. Expired leases stay exclusive through restart grace and never return to idle automatically. Explicit owner termination, admin action and creation rollback are separate decisions. When the account limit is exactly full with no reservation and no reaping or rollback row, a request evicts the unquarantined idle pod with the earliest idle expiry, from any pool, before its own pod is created. A failed eviction returns account_limit and the sweep finishes that deletion later. The first cycle and clock jumps suppress automatic destruction.

Configure a conservative launch rate. Billing uses provider hourly buckets and may include the start bucket in full. Set an optional alerts.webhook to receive JSON key and severity. Bootstrap tokens use name, role and SHA-256 digest. Revocation survives restart.

Phase two registers the Linode provider (`providers/linode`) with its own
managed node table (`004_linode.sql`), declarative inventory and templates,
plan and drift comparison, explicit apply route and reconciliation tick. It
shares principals, audit, destruction proof and operation-key idempotency.
Declared inventory nodes resolve profiles with deep-merged overrides; the
rendered bundle holds the systemd unit, isolation drop-ins, child slice,
IPv4 preference unit, tmpfiles entry, bootstrap script and control-plane plan.

Drift evaluation separates API facts (instance exists, status, region, type,
tags, backups) from read-only SSH snapshots. SSH findings are classified as
`safe_online`, `restart_required` or `replace_required`. Apply runs per node
in inventory order, writes only the drift pieces requested, holds restarts
while workloads are active unless forced, verifies health after applying and
stops early on failure by default.

All Linode deletion goes through `providers/linode/destroyer.py`, which records
intent, enforces deletion protection (persistent role, protected flag, tags,
ids and labels) and audits the outcome. Provision and replace use an
Idempotency-Key over the shared operations table. Guardrails bound live node
counts, managed rows, per-node and account hourly cost and creation rate.
The autoscaler exposes a policy interface, a threshold policy for ephemeral
nodes and evaluate/execute routes.

# AWS design notes

This is a migration design, not a deployed environment or cost estimate.

## Service boundaries

- API Gateway exposes the tenant-facing API; a validated authorizer derives tenant identity and limits product-service scopes.
- Lambda handles entitlement checks and usage reservations. The identity comes from verified claims or authenticated service credentials, never a request body field.
- DynamoDB stores plan assignments, per-period feature usage and immutable reservation outcomes.
- CloudWatch records service latency, transaction conflicts and decision counts. Avoid API keys, raw customer identifiers and event payloads in logs or metric dimensions.

The customer-facing usage snapshot is not a billing statement. Billing integration would reconcile accepted events to a separate financial ledger.

## Proposed data model

| Entity | Partition key | Sort key | Important values |
| --- | --- | --- | --- |
| Plan assignment | TENANT#id | PLAN | plan, revision |
| Usage | TENANT#id#YYYY-MM | FEATURE#name | units, revision |
| Outcome | TENANT#id | EVENT#key | feature, units, recorded time, decision, status |

The event key must remain unique across months within a tenant. TTL cannot silently remove keys during the documented retry window. Decide retention and privacy requirements before enabling expiration.

## Reservation transaction

1. Strongly read the current plan assignment, matching usage counter, and prior event. If the event exists and the request payload matches, return its stored decision; otherwise return a conflict.
2. Determine the decision from the observed plan revision and counter state.
3. For an allowed request, transact a condition check on the plan revision, a conditional counter update (expected revision or absence), and a conditional event insert (event must not exist).
4. For a rejected request, transact condition checks on the observed plan/counter and the same conditional event insert; this ensures a denial is based on consistent state.
5. When the transaction fails a condition, re-read and recompute with bounded retries and jitter. If the outcome of a write is uncertain, look up the event before retrying. Never trust a stale advisory check.
6. Return the committed result.

A plan change updates its revision. Requests that race with the change must re-evaluate, rather than consuming against the old quota. This preserves the local contract without relying on a single Lambda instance.

## Delivery and operational tradeoffs

A hot tenant/feature counter is a serialization point. Before sharding it, measure contention: exact, globally enforced quotas are not a simple sum of independently updated shards. A future design could allocate bounded sub-quotas per region or shard, with documented availability tradeoffs.

Integration tests should exercise genuine DynamoDB conditional failures, duplicate delivery during a timeout, plan changes during a transaction, and midnight UTC rollover. Use least-privilege roles and explicit log retention; organization-specific infrastructure and secrets should stay out of the public repo. No resources have been provisioned.

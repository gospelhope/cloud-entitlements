# cloud-entitlements

A tenant-scoped service for subscription feature access, usage metering and quota enforcement. The goal is to keep commercial rules out of individual product services and give support teams a consistent answer when a customer asks why an action was blocked.

The first version runs locally with FastAPI and SQLite. It includes a tenant console, an OpenAPI reference and regression tests for the parts that are easy to get wrong: retries, tenant isolation, plan changes and concurrent quota consumption.

## Run locally

Python 3.11+:

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python -m app.cli create acme starter
python -m app.cli create northwind growth
uvicorn app.main:create_app --factory
```

Each create command generates a different API key and prints it once. Store the keys securely for the demo; the server stores only their SHA-256 hashes. Open [the console](http://127.0.0.1:8000/) and enter one key, or use [Swagger UI](http://127.0.0.1:8000/docs). The console connects to the running API, not mock data. Use a second key to verify that tenants cannot see each other's usage.

To run against a different database, set `ENTITLEMENTS_DB` before using the CLI and starting the API. The default is `entitlements.db` in the current directory. No AWS credentials or paid resources are needed.

## Subscription model

| Feature / monthly limit | starter | growth |
| --- | ---: | ---: |
| API requests | 100 | 1,000 |
| Export rows | Disabled | 5,000 |

Monthly quotas reset at midnight UTC on the first of the month. Upgrades and downgrades take effect for new decisions immediately, but existing consumption is not discarded. A downgraded tenant that has exceeded its new limit cannot consume more until the next period or another plan change.

To change a tenant's plan locally:

```bash
python -m app.cli set-plan acme growth
```

## API

All protected routes derive the tenant from the bearer key. Callers cannot specify another tenant in a request body.

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/features` | Feature catalog and limits for this tenant |
| GET | `/v1/usage` | Current usage and remaining capacity (same snapshot) |
| POST | `/v1/entitlements/check` | Evaluate a proposed action without reserving units |
| POST | `/v1/usage/events` | Reserve units atomically |
| GET | `/v1/audit?limit=25` | Review recent original decisions |
| GET | `/health` | Process liveness |

For example, enter the generated key without saving it to shell history:

```bash
read -rs -p "Tenant API key: " TOKEN; echo
curl -s http://127.0.0.1:8000/v1/usage \
  -H "Authorization: Bearer $TOKEN"

curl -s http://127.0.0.1:8000/v1/entitlements/check \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"feature":"api_requests","units":40}'

curl -s http://127.0.0.1:8000/v1/usage/events \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"feature":"api_requests","units":40,"event_key":"order-123"}'
```

Repeat the last request unchanged. It returns the original decision with `"replayed": true` instead of charging another 40 units. Changing units or feature for the same key returns HTTP 409. Keys are scoped to each tenant and retained across billing periods.

A reserve request responds with 200 when accepted, 403 for a disabled feature, 429 when the quota is exhausted, and 422 for invalid input. Both accepted and denied decisions are saved. A denied event will keep returning its original result even after a plan upgrade; a genuinely new attempt needs a new key. A check always returns an advisory decision and cannot guarantee that units will still be available by the time a reserve call arrives.

## Design

```mermaid
flowchart LR
    Consumer[Product service or console] --> Auth[Bearer key]
    Auth --> API[FastAPI]
    API --> Catalog[Plan catalog]
    API --> Ledger[(SQLite)]
    Ledger --> Usage[Monthly counters]
    Ledger --> Events[Idempotency and decision log]
```

A SQLite write transaction acquires its lock before reading the current plan, prior event and usage counter. It updates the monthly counter and inserts the original decision together. This avoids the check-then-write race in a distributed product where two requests could otherwise spend the same remaining capacity. Each counter has a composite tenant/period/feature key; each event has a tenant/event key.

The console demonstrates an operator's view using the same tenant-scoped API. Provisioning and plan changes are CLI-only so the HTTP service cannot be used to elevate a tenant's plan. See [cloud design notes](docs/cloud-design.md) for the proposed AWS migration.

## Tests

```bash
python -m unittest discover -s tests -v
```

The suite checks unauthorized requests, invalid input and tenant overrides, access by tier, quota boundaries, downgrade behavior, UTC rollover, retry semantics, persistence, concurrency, audit limits and the HTTP contract. It uses temporary databases and real storage transactions.

## Scope and limitations

This is a local reference implementation, not a deployed billing system. It uses a fixed plan catalog and assumes a trusted product service reports the correct usage units; it does not calculate invoices. SQLite serializes writers and is suitable for a single-node demo, not a multi-region service. Keys are long random credentials, but the service still needs expiry, rotation, TLS, a production identity provider and operator authorization before external exposure. The audit log records usage decisions (not changes to customer plans), and it has no retention policy yet. There is no refund/reversal workflow, so the caller should define what happens when a reservation succeeds but downstream work fails.

Next: move the storage contract to DynamoDB with conditional transactions, add authenticated control-plane plan management, and test failure/reconciliation scenarios.

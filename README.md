# AI Integration Service

[![CI](https://github.com/kdromanovich/ai-integration-service/actions/workflows/ci.yml/badge.svg)](https://github.com/kdromanovich/ai-integration-service/actions/workflows/ci.yml)

[Русская версия](README_RU.md)

A production-oriented integration **reference backend** built with **Python, FastAPI, PostgreSQL, Redis and Celery**. It accepts jobs through an authenticated API, enforces idempotency, queues work, retries transient failures with exponential backoff and exposes job status for polling or callback-based integration.

## Architecture

```mermaid
flowchart LR
    C[Client] --> API[FastAPI]
    API --> |Job + delivery in one transaction| PG[(PostgreSQL)]
    API --> R[(Redis)]
    PG --> |Due jobs| D[Dispatcher]
    D --> Q[Celery queue]
    Q --> W[Worker]
    W --> U[Configured upstream API]
    W --> PG
    W --> CB[Optional webhook callback]
```

## Features

- authenticated REST API;
- `Idempotency-Key` support to prevent duplicate work;
- PostgreSQL job state;
- Redis broker/result backend and API rate-limit counter;
- Celery worker queue;
- bounded exponential retry policy;
- configurable upstream integration;
- optional callback delivery;
- demo upstream endpoint so the stack works locally without an external service;
- Docker Compose, tests, Ruff and GitHub Actions.

## End-to-end verification

The CI smoke test starts the API, PostgreSQL, Redis and the worker **without the dispatcher**. It creates a job and resubmits the same key. Both calls must return the same queued job. Only then does it start the dispatcher and check the upstream response persisted by the worker.

Run the delivery state machine offline with Python 3.12 and SQLite 3.35 or newer.

```bash
python -m unittest discover -s tests -p 'test_outbox.py' -v
```

Reproduce the recovery scenario in a fresh Compose project with the sample environment.

```bash
cp .env.example .env
docker compose build
docker compose up -d api worker
python tests/smoke_docker.py --resume-dispatcher
```

## Delivery guarantees

Each API submission commits a job and its delivery record together. The dispatcher claims due records using PostgreSQL row locks with `SKIP LOCKED`, commits a lease, then publishes to Celery outside the transaction. Run `python -m app.dispatcher` alongside the API and workers if starting manually. Compose starts it automatically.

| Event | What happens |
| --- | --- |
| Broker outage, lost message or dispatcher crash | An unclaimed lease is offered again after 30 seconds with the same token. |
| Duplicate message | An atomic claim lets one worker start the HTTP call. Other copies return immediately. |
| Worker dies during processing | Expiry issues a new token. A stale result cannot overwrite the new attempt. The work lease is the larger of 90 seconds and five times the HTTP timeout. |
| Transport failure, HTTP 408, 425, 429 or 5xx | The job returns to the durable queue after 2, 4, 8, 16 or 32 seconds. The sixth failed execution ends the job. |
| Other HTTP failure or invalid JSON object | The failure is terminal. Poll the job for its status. |

Delivery is **at least once**. The upstream receives the same job ID as its `Idempotency-Key` across retries. If it ignores that header, a crash after an external side effect can repeat the effect. Keep host clocks synchronized and size leases for realistic response times. Callbacks are best effort and may be absent after a crash or lease expiry. Completed delivery rows are retained alongside jobs. Add a retention policy for long-lived deployments.

For an upgrade, stop old workers and producers first. The API creates the new table at startup. The dispatcher recovers existing queued or processing jobs on startup. Reconcile old in-flight side effects before enabling it, since legacy upstream requests lacked the idempotency header. The offline tests exercise the SQL transitions using SQLite. PostgreSQL row locking and the actual broker require the Compose stack.

## Quick start

```bash
cp .env.example .env
docker compose up --build
```

Swagger: `http://localhost:8002/docs`

### Create a job

```bash
curl -X POST http://localhost:8002/v1/jobs \
  -H 'content-type: application/json' \
  -H 'x-api-key: change-me' \
  -H 'Idempotency-Key: demo-job-0001' \
  -d '{"payload":{"customer_id":42,"task":"enrich"}}'
```

Submitting the same idempotency key returns the same job instead of creating a duplicate.

## Why this matters for an AI/automation portfolio

The service shows the point where workflow automation becomes backend engineering: durable state, queues, retries, idempotency, API contracts, worker processes and failure handling. An AI model or third-party API can be placed behind `UPSTREAM_API_URL` without changing the orchestration pattern.

## Scope and production hardening

This is a portfolio reference implementation, not a claim of a live customer production deployment. For an internet-facing deployment add Alembic migrations, distributed tracing, a callback domain allowlist, secrets management, TLS termination and stronger tenant-aware rate limiting.

## License

MIT

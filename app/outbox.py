"""Delivery state transitions. Every function executes inside the caller's transaction."""

from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

Query = Callable[[str, dict], Mapping[str, Any] | None]
MAX_ATTEMPTS = 6
QUEUE_LEASE = 30


def backoff_seconds(retry_number: int) -> int:
    return min(2 ** max(retry_number, 1), 60)


def enqueue(query: Query, job_id: str, now: int) -> None:
    query("""
        INSERT INTO job_delivery (job_id, phase, due_at, attempts, token)
        VALUES (:id, 'ready', :now, 0, NULL)
    """, {"id": job_id, "now": now})


def recover_legacy(query: Query, now: int) -> None:
    """Run on dispatcher startup after stopping all pre-outbox workers."""
    query("""
        INSERT INTO job_delivery (job_id, phase, due_at, attempts, token)
        SELECT id, 'ready', :now, 0, NULL FROM jobs
        WHERE status IN ('queued', 'processing')
        ON CONFLICT (job_id) DO NOTHING
    """, {"now": now})


def reserve(query: Query, now: int, *, postgres: bool = True) -> tuple[str, str] | None:
    # Concurrent PostgreSQL dispatchers skip rows another dispatcher is claiming.
    lock = " FOR UPDATE SKIP LOCKED" if postgres else ""
    row = query("""
        SELECT job_id, token, phase, attempts FROM job_delivery
        WHERE due_at <= :now AND phase <> 'done'
        ORDER BY due_at, job_id LIMIT 1
    """ + lock, {"now": now})
    if row is None:
        return None
    job_id = row["job_id"]
    if row["phase"] == "running" and row["attempts"] >= MAX_ATTEMPTS:
        finish(query, job_id, row["token"], now, error="Final worker lease expired")
        return None
    # Reuse an unclaimed token so an unusually slow queue cannot starve old messages.
    token = row["token"] if row["phase"] == "sent" else str(uuid4())
    query("""
        UPDATE job_delivery SET phase='sent', token=:token, due_at=:due
        WHERE job_id=:id
    """, {"id": job_id, "token": token, "due": now + QUEUE_LEASE})
    return job_id, token


def claim(query: Query, job_id: str, token: str, now: int, lease: int) -> Mapping | None:
    """Only one delivery of a token can make this transition."""
    won = query("""
        UPDATE job_delivery SET phase='running', due_at=:due, attempts=attempts+1
        WHERE job_id=:id AND token=:token AND phase='sent'
        RETURNING job_id
    """, {"id": job_id, "token": token, "due": now + lease})
    if won is None:
        return None
    return query("""
        UPDATE jobs SET status='processing', updated_at=:updated WHERE id=:id
        RETURNING request_json, callback_url
    """, {"id": job_id, "updated": datetime.fromtimestamp(now, timezone.utc)})


def finish(
    query: Query, job_id: str, token: str, now: int, *,
    result_json: str | None = None, error: str | None = None, retryable: bool = False,
) -> str:
    """Fence a late worker before writing any result or emitting a callback."""
    if (result_json is None) == (error is None):
        raise ValueError("Supply either a result or an error")
    row = query("""
        UPDATE job_delivery SET phase='done', token=NULL
        WHERE job_id=:id AND token=:token AND phase='running'
        RETURNING attempts
    """, {"id": job_id, "token": token})
    if row is None:
        return "stale"
    status = "completed" if error is None else "failed"
    if error is not None and retryable and row["attempts"] < MAX_ATTEMPTS:
        status = "queued"
        query("""
            UPDATE job_delivery SET phase='ready', due_at=:due WHERE job_id=:id
        """, {"id": job_id, "due": now + backoff_seconds(row["attempts"])})
    query("""
        UPDATE jobs SET status=:status, response_json=:result, error=:error,
                        updated_at=:updated WHERE id=:id
    """, {"id": job_id, "status": status, "result": result_json, "error": error,
          "updated": datetime.fromtimestamp(now, timezone.utc)})
    return status

from __future__ import annotations

import json
import logging
import time

import httpx

from app.celery_app import celery
from app.config import get_settings
from app.db import SessionLocal, transaction_query
from app.outbox import backoff_seconds as backoff_seconds
from app.outbox import claim, finish

settings = get_settings()
logger = logging.getLogger(__name__)


def _callback(url: str | None, body: dict) -> None:
    if not url:
        return
    try:
        response = httpx.post(url, json=body, timeout=5.0)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        # Callback delivery is best-effort in this reference implementation.
        logger.warning("Callback delivery failed: %s", exc)


@celery.task(name="process_integration_job", ignore_result=True)
def process_job(job_id: str, token: str | None = None):
    if not token:
        # Legacy messages are replaced by dispatcher startup recovery.
        return {"status": "legacy"}
    lease = max(90, settings.request_timeout_seconds * 5)
    with SessionLocal.begin() as session:
        job = claim(transaction_query(session), job_id, token, int(time.time()), lease)
    if job is None:
        return {"status": "duplicate"}

    result = error = result_json = None
    retryable = False
    try:
        with httpx.Client(timeout=settings.request_timeout_seconds) as client:
            response = client.post(
                settings.upstream_api_url,
                json=json.loads(job["request_json"]),
                headers={"Idempotency-Key": job_id},
            )
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict):
                raise ValueError("Upstream must return a JSON object")
            result_json = json.dumps(result, allow_nan=False)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        retryable = code in (408, 425, 429) or 500 <= code < 600
        error = f"Upstream HTTP {code}"
    except httpx.RequestError as exc:
        error = f"Upstream transport error: {type(exc).__name__}"
        retryable = True
    except ValueError:
        error = "Invalid upstream response"

    with SessionLocal.begin() as session:
        status = finish(
            transaction_query(session), job_id, token, int(time.time()),
            result_json=result_json, error=error, retryable=retryable,
        )
    if status in {"completed", "failed"}:
        detail = {"result": result} if status == "completed" else {"error": error}
        _callback(job["callback_url"], {"job_id": job_id, "status": status, **detail})
    return {"status": status}

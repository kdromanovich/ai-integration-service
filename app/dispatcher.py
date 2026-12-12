"""Run one or more dispatchers with python -m app.dispatcher."""

import logging
import time

from app.db import SessionLocal, transaction_query
from app.outbox import recover_legacy, reserve
from app.tasks import process_job

logger = logging.getLogger(__name__)


def dispatch_one() -> bool:
    with SessionLocal.begin() as session:
        delivery = reserve(transaction_query(session), int(time.time()))
    if delivery is None:
        return False
    # The lease is already durable. A crash or a failed publish is retried when it expires.
    process_job.apply_async(args=delivery, retry=False, ignore_result=True)
    return True


def main():
    logging.basicConfig(level=logging.INFO)
    with SessionLocal.begin() as session:
        recover_legacy(transaction_query(session), int(time.time()))
    while True:
        try:
            if not dispatch_one():
                time.sleep(0.5)
        except Exception:
            logger.exception("Dispatch failed. Outstanding leases will be retried.")
            time.sleep(2)


if __name__ == "__main__":
    main()

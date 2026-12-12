"""Offline SQL transition tests. SQLite 3.35+ is needed for UPDATE RETURNING."""

import sqlite3
import unittest

from app.outbox import (
    MAX_ATTEMPTS,
    QUEUE_LEASE,
    backoff_seconds,
    claim,
    enqueue,
    finish,
    recover_legacy,
    reserve,
)


class OutboxTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE jobs(
                id TEXT PRIMARY KEY, status TEXT DEFAULT 'queued',
                request_json TEXT DEFAULT '{}', response_json TEXT,
                callback_url TEXT, updated_at TEXT, error TEXT
            );
            CREATE TABLE job_delivery(
                job_id TEXT PRIMARY KEY REFERENCES jobs(id), phase TEXT NOT NULL,
                due_at INTEGER NOT NULL, token TEXT, attempts INTEGER NOT NULL
            );
        """)

    def sql(self, statement, params):
        if "updated" in params:
            params["updated"] = params["updated"].isoformat()
        return self.db.execute(statement, params).fetchone()

    def submit(self):
        self.db.execute("INSERT INTO jobs(id) VALUES ('a')")
        enqueue(self.sql, "a", 0)

    def reserve(self, now):
        with self.db:
            return reserve(self.sql, now, postgres=False)

    def job(self):
        return self.db.execute("SELECT * FROM jobs WHERE id='a'").fetchone()

    def test_failed_transaction_leaves_no_half_job(self):
        with self.assertRaises(sqlite3.IntegrityError), self.db:
            self.submit()
            enqueue(self.sql, "a", 0)
        self.assertIsNone(self.job())
        self.assertIsNone(self.reserve(0))

    def test_broker_outage_then_duplicate_delivery(self):
        with self.db:
            self.submit()
        lost = self.reserve(0)
        self.assertIsNone(self.reserve(QUEUE_LEASE - 1))
        replay = self.reserve(QUEUE_LEASE)
        self.assertEqual(lost, replay)
        with self.db:
            self.assertIsNotNone(claim(self.sql, *replay, QUEUE_LEASE, 90))
            self.assertIsNone(claim(self.sql, *lost, QUEUE_LEASE, 90))
            status = finish(self.sql, *replay, 32, result_json='{"ok":true}')
        self.assertEqual(status, "completed")
        self.assertEqual(self.job()["response_json"], '{"ok":true}')
        self.assertIsNone(self.reserve(1000))
        self.assertIsNone(claim(self.sql, *lost, 1000, 90))

    def test_worker_death_fences_late_result(self):
        self.submit()
        old = self.reserve(0)
        claim(self.sql, *old, 0, 90)
        self.assertIsNone(self.reserve(89))
        new = self.reserve(90)
        self.assertNotEqual(old, new)
        self.assertIsNotNone(claim(self.sql, *new, 90, 90))
        self.assertEqual(finish(self.sql, *old, 91, error="late"), "stale")
        self.assertEqual(self.job()["status"], "processing")
        self.assertEqual(finish(self.sql, *new, 92, result_json="{}"), "completed")

    def test_worker_crashes_stop_at_limit(self):
        self.submit()
        for i in range(MAX_ATTEMPTS):
            now = 90 * i
            self.assertIsNotNone(claim(self.sql, *self.reserve(now), now, 90))
        self.assertIsNone(self.reserve(90 * MAX_ATTEMPTS))
        self.assertEqual(self.job()["status"], "failed")

    def test_transient_errors_respect_backoff_and_limit(self):
        self.submit()
        now = 0
        for attempt in range(1, MAX_ATTEMPTS + 1):
            message = self.reserve(now)
            self.assertIsNotNone(claim(self.sql, *message, now, 90))
            status = finish(self.sql, *message, now, error="HTTP 503", retryable=True)
            if attempt < MAX_ATTEMPTS:
                self.assertEqual(status, "queued")
                now += backoff_seconds(attempt)
                self.assertIsNone(self.reserve(now - 1))
        self.assertEqual(status, "failed")
        self.assertEqual(self.job()["error"], "HTTP 503")
        self.assertIsNone(self.reserve(1000))

    def test_permanent_error_is_terminal(self):
        self.submit()
        message = self.reserve(0)
        claim(self.sql, *message, 0, 90)
        self.assertEqual(finish(self.sql, *message, 1, error="HTTP 400"), "failed")
        self.assertIsNone(self.reserve(1000))

    def test_legacy_recovery_is_repeatable_and_preserves_live_lease(self):
        self.db.executemany(
            "INSERT INTO jobs(id,status) VALUES (?,?)",
            [("a", "queued"), ("b", "processing"), ("c", "completed"), ("d", "failed")],
        )
        recover_legacy(self.sql, 0)
        self.assertEqual(self.reserve(0)[0], "a")
        recover_legacy(self.sql, 1)
        self.assertEqual(self.reserve(1)[0], "b")
        self.assertIsNone(self.reserve(2))


if __name__ == "__main__":
    unittest.main()

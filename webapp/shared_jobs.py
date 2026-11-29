"""PostgreSQL queue primitives for a multi-instance Video Studio deployment."""
from __future__ import annotations

from contextlib import contextmanager

from psycopg import connect
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

# Session lock: only one runner can submit GPU work across the deployment.
WORKER_LOCK = 760_311_504
TERMINAL = ("done", "error", "cancelled")


class SharedJobs:
    def __init__(self, dsn: str):
        self.dsn = dsn

    def _connect(self):
        return connect(self.dsn, row_factory=dict_row, connect_timeout=5)

    def initialise(self):
        with self._connect() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS video_studio_jobs (
                    id text PRIMARY KEY,
                    created_at timestamptz NOT NULL DEFAULT now(),
                    state text NOT NULL CHECK (state IN ('queued', 'running', 'done', 'error', 'cancelled')),
                    manifest jsonb NOT NULL,
                    status jsonb NOT NULL,
                    cancel_requested boolean NOT NULL DEFAULT false,
                    video_key text
                )
            """)

    def enqueue(self, job_id: str, manifest: dict, status: dict):
        with self._connect() as db:
            db.execute(
                "INSERT INTO video_studio_jobs (id, state, manifest, status) VALUES (%s, 'queued', %s, %s)",
                (job_id, Jsonb(manifest), Jsonb(status)),
            )

    def get(self, job_id: str):
        with self._connect() as db:
            return db.execute(
                "SELECT id, state, status, cancel_requested, video_key FROM video_studio_jobs WHERE id = %s",
                (job_id,),
            ).fetchone()

    def list(self):
        with self._connect() as db:
            return db.execute(
                "SELECT id, state, status, cancel_requested, video_key FROM video_studio_jobs ORDER BY created_at DESC"
            ).fetchall()

    def cancel(self, job_id: str) -> bool:
        with self._connect() as db:
            return db.execute("""
                UPDATE video_studio_jobs SET cancel_requested = true,
                    state = CASE WHEN state = 'queued' THEN 'cancelled' ELSE state END
                WHERE id = %s AND state IN ('queued', 'running')
            """, (job_id,)).rowcount == 1

    @contextmanager
    def worker(self):
        """Hold the worker lock across claim, render and finish. Use only one thread per session."""
        with self._connect() as db:
            if not db.execute("SELECT pg_try_advisory_lock(%s) AS locked", (WORKER_LOCK,)).fetchone()["locked"]:
                yield None
                return
            # A previous worker can have lost its connection while rendering. Keep its job
            # recorded and require an explicit retry instead of automatically renting again.
            db.execute("""
                UPDATE video_studio_jobs SET state = 'error',
                  status = status || '{"error":"The previous render worker stopped before finishing."}'::jsonb
                WHERE state = 'running'
            """)
            db.commit()
            yield SharedWorker(db)


class SharedWorker:
    def __init__(self, db):
        self._db = db

    def claim(self):
        with self._db.transaction():
            if self._db.execute("SELECT 1 FROM video_studio_jobs WHERE state = 'running' LIMIT 1").fetchone():
                raise RuntimeError("Finish the current job before claiming another.")
            return self._db.execute("""
                UPDATE video_studio_jobs SET state = 'running'
                WHERE id = (
                  SELECT id FROM video_studio_jobs WHERE state = 'queued'
                  ORDER BY created_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
                )
                RETURNING id, manifest, status
            """).fetchone()

    def progress(self, job_id: str, status: dict) -> bool:
        """Publish status and return whether the renderer should stop."""
        with self._db.transaction():
            row = self._db.execute("""
                UPDATE video_studio_jobs SET status = %s
                WHERE id = %s AND state = 'running' RETURNING cancel_requested
            """, (Jsonb(status), job_id)).fetchone()
            return row is None or row["cancel_requested"]

    def finish(self, job_id: str, state: str, status: dict, video_key: str | None = None):
        if state not in TERMINAL or (state == "done") != bool(video_key):
            raise ValueError("A completed job requires an uploaded video key.")
        with self._db.transaction():
            changed = self._db.execute("""
                UPDATE video_studio_jobs SET state = %s, status = %s, video_key = %s
                WHERE id = %s AND state = 'running'
            """, (state, Jsonb(status), video_key, job_id)).rowcount
            if changed != 1:
                raise RuntimeError("The job is no longer running.")

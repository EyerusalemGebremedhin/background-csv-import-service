"""Background worker entrypoint (Phase 5).

Run separately from the API, e.g.:

    python -m app.workers.run

The loop claims pending jobs with SELECT ... FOR UPDATE SKIP LOCKED and
processes them. It shuts down gracefully on SIGTERM/SIGINT. Lease-based
reclamation and retries are added in Phase 6.
"""

import os
import signal
import socket
import time

from app.core.config import settings
from app.database import SessionLocal
from app.workers import processor


def _worker_id() -> str:
    return os.environ.get("WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}"


def main() -> int:
    worker_id = _worker_id()
    stop = {"requested": False}

    def _handle_stop(_signum, _frame):
        stop["requested"] = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    print(f"[worker {worker_id}] started", flush=True)
    while not stop["requested"]:
        db = SessionLocal()
        job_id = None
        try:
            job = processor.claim_next_job(db, worker_id)
            if job is None:
                db.close()
                time.sleep(settings.WORKER_POLL_INTERVAL_SECONDS)
                continue
            job_id = job.id
            print(
                f"[worker {worker_id}] claimed job {job_id} "
                f"(total_rows={job.total_rows})",
                flush=True,
            )
            summary = processor.process_job(
                db, job, batch_size=settings.WORKER_BATCH_SIZE
            )
            print(
                f"[worker {worker_id}] job {job_id} completed "
                f"(processed={summary['total_rows']} "
                f"success={summary['successful_rows']} "
                f"failed={summary['failed_rows']})",
                flush=True,
            )
        except Exception as exc:  # keep the worker alive; surface the failure
            db.rollback()
            if job_id is not None:
                processor.mark_job_failed(db, job_id, repr(exc))
            print(
                f"[worker {worker_id}] error while processing job {job_id}: {exc!r}",
                flush=True,
            )
        finally:
            db.close()

    print(f"[worker {worker_id}] stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
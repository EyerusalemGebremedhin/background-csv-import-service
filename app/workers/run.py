"""Background worker entrypoint (Phases 5-6).

Run separately from the API, e.g.:

    python -m app.workers.run

The loop claims pending jobs (reclaiming expired leases) with
SELECT ... FOR UPDATE SKIP LOCKED, processes them with lease heartbeats, and
retries failed jobs with backoff. It shuts down gracefully on SIGTERM/SIGINT
(handing the in-progress job back to the queue) and stays alive on errors.
Lease-based reclamation, retry limits and crash recovery are handled by
app.workers.processor.
"""

import os
import signal
import socket
import threading
import time

from app.core.config import settings
from app.database import SessionLocal
from app.workers import processor


def _worker_id() -> str:
    return os.environ.get("WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}"


def main() -> int:
    worker_id = _worker_id()
    stop_event = threading.Event()

    def _handle_stop(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    print(f"[worker {worker_id}] started", flush=True)
    while not stop_event.is_set():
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
                f"(attempt={job.attempt_count}/{job.max_attempts} "
                f"total_rows={job.total_rows})",
                flush=True,
            )
            summary = processor.process_job(
                db,
                job,
                batch_size=settings.WORKER_BATCH_SIZE,
                stop_event=stop_event,
            )
            if summary.get("stopped"):
                print(
                    f"[worker {worker_id}] job {job_id} handed back to queue",
                    flush=True,
                )
                break
            print(
                f"[worker {worker_id}] job {job_id} completed "
                f"(processed={summary.get('total_rows')} "
                f"success={summary.get('successful_rows')} "
                f"failed={summary.get('failed_rows')})",
                flush=True,
            )
        except processor.LeaseLostError as exc:
            # Another worker owns the job now; leave it to them.
            db.rollback()
            print(f"[worker {worker_id}] lease lost on job {job_id}: {exc}", flush=True)
        except Exception as exc:
            db.rollback()
            if job_id is not None:
                processor.handle_processing_error(db, job_id, repr(exc))
            print(
                f"[worker {worker_id}] error on job {job_id}: {exc!r}",
                flush=True,
            )
        finally:
            db.close()

    print(f"[worker {worker_id}] stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
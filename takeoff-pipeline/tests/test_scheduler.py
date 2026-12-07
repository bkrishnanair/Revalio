import threading
from unittest.mock import patch

from takeoff.api.schemas import build_job
from takeoff.core.errors import RenderError, VisionUnavailable
from takeoff.core.models import Measurement
from takeoff.core.retry import RetryPolicy
from takeoff.reporting import totals
from takeoff.scheduler import backoff, completion, dispatcher
from takeoff.scheduler.orchestrator import run_job
from takeoff.services import limiter, metrics, vision
from takeoff.storage import repo_jobs, repo_pages
from takeoff.storage.db import Database


def test_small_job_completes(db):
    # Keep this starter smoke test independent of transient dependency failures.
    with patch("takeoff.workers.page_worker.vision_client.analyze", return_value=Measurement(10.0)), patch(
        "takeoff.workers.page_worker.progress.publish"
    ):
        row = run_job(db, "s-1", 8)
    assert row["status"] == "complete"
    assert row["pages_done"] == 8


def test_backoff_grows_and_is_capped():
    policy = RetryPolicy(max_attempts=6, base_s=0.1, cap_s=0.5, jitter=False)
    delays = [backoff.delay(policy, a) for a in range(1, 7)]
    assert delays == [0.1, 0.2, 0.4, 0.5, 0.5, 0.5]


def test_permanent_errors_are_not_retried(db):
    job = build_job("s-2", 1)
    repo_jobs.create(db, job)
    policy = RetryPolicy(max_attempts=4, base_s=0.0, cap_s=0.0, jitter=False)
    with patch("takeoff.scheduler.dispatcher.handler.invoke", side_effect=RenderError("bad")) as invoke:
        ok = dispatcher.run_page(db, job, 1, limiter.local(1), policy)
    assert ok is False
    assert invoke.call_count == 1
    assert repo_jobs.get(db, "s-2")["pages_failed"] == 1


def test_transient_errors_are_retried_then_succeed(db):
    job = build_job("s-3", 1)
    repo_jobs.create(db, job)
    policy = RetryPolicy(max_attempts=4, base_s=0.0, cap_s=0.0, jitter=False)
    with patch(
        "takeoff.scheduler.dispatcher.handler.invoke",
        side_effect=[VisionUnavailable("429"), VisionUnavailable("429"), Measurement(1.0)],
    ) as invoke:
        ok = dispatcher.run_page(db, job, 1, limiter.local(1), policy)
    assert ok is True
    assert invoke.call_count == 3


def test_concurrent_jobs_share_vision_gate():
    limiter.reset_registry()
    specs = [("cg-1", 31, "ARCH_A"), ("cg-2", 32, "ARCH_B"), ("cg-3", 33, "ARCH_C"), ("cg-4", 34, "ARCH_D")]
    dbs = [Database() for _ in specs]
    rows = [None] * len(specs)

    def target(i):
        jid, pages, sheet = specs[i]
        rows[i] = run_job(dbs[i], jid, pages, scale=48, sheet_size=sheet)

    try:
        with patch("takeoff.workers.page_worker.progress.publish"):
            threads = [threading.Thread(target=target, args=(i,)) for i in range(len(specs))]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
    finally:
        for d in dbs:
            d.close()

    assert vision.SERVICE.throttled_count == 0
    assert metrics.counter("vision.throttled") == 0
    assert all(r["status"] == "complete" for r in rows)


def test_corrupt_page_settles_job_instead_of_hanging(db):
    assert completion.is_settled({"pages_done": 119, "pages_failed": 1, "total_pages": 120}) is True
    row = run_job(db, "s-120", 120, scale=48, sheet_size="ARCH_D")
    assert row["status"] == "complete"
    assert row["pages_done"] == 119
    assert row["pages_failed"] == 1
    assert totals.measured_pages(db, "s-120") == 119
    assert repo_pages.count_by_status(db, "s-120") == {"done": 119, "failed": 1}



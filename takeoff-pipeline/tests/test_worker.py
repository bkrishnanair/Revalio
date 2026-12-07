from unittest.mock import patch

import pytest

from takeoff.api.schemas import build_job
from takeoff.core.errors import ProgressPublishError, RenderError
from takeoff.core.models import Measurement, PageContext
from takeoff.reporting import totals
from takeoff.scheduler.orchestrator import run_job
from takeoff.services import limiter
from takeoff.storage import repo_jobs, repo_pages, repo_results
from takeoff.workers import handler, render
from takeoff.workers.page_worker import process_page


def _ctx(job, page_no, attempt=1, rid="rid-1"):
    return PageContext(job=job, page_no=page_no, attempt=attempt, invocation_id=rid, gate=limiter.local(4))


def test_single_page_produces_a_result(db):
    job = build_job("w-1", 1)
    repo_jobs.create(db, job)
    with patch("takeoff.workers.page_worker.progress.publish"):
        measurement = process_page(db, _ctx(job, 1))
    assert measurement.area_sqft > 0
    assert len(repo_results.rows(db, "w-1")) == 1
    assert repo_jobs.get(db, "w-1")["pages_done"] == 1


def test_corrupt_page_is_rejected(db):
    job = build_job("w-2", 100)
    repo_jobs.create(db, job)
    with pytest.raises(RenderError):
        process_page(db, _ctx(job, 97))


def test_render_is_stable_for_the_same_page():
    job = build_job("w-3", 10)
    assert render.render_page(job, 4).data == render.render_page(job, 4).data


def test_receipts_are_idempotent_across_deliveries():
    """Repeated deliveries of the same page must collide on the receipt key
    so at-least-once retries cannot insert duplicate rows."""
    job = build_job("w-4", 10)
    a = _ctx(job, 5, attempt=1, rid="aaa").receipt
    b = _ctx(job, 5, attempt=2, rid="bbb").receipt
    assert a == b
    assert len(a) == 24


def test_handler_builds_a_context_with_a_request_id(db):
    job = build_job("w-5", 2)
    repo_jobs.create(db, job)
    with patch("takeoff.workers.page_worker.progress.publish"):
        measurement = handler.invoke(db, job, 2, 1, limiter.local(2))
    assert measurement.area_sqft > 0


def test_duplicate_page_delivery_does_not_double_count(db):
    job = build_job("w-6", 1)
    repo_jobs.create(db, job)
    with patch("takeoff.workers.page_worker.vision_client.analyze", return_value=Measurement(25.0)), patch(
        "takeoff.workers.page_worker.progress.publish"
    ):
        handler.invoke(db, job, 1, 1, limiter.local(2))
        handler.invoke(db, job, 1, 2, limiter.local(2))
    assert repo_results.count(db, "w-6") == 1
    assert totals.job_total(db, "w-6") == pytest.approx(25.0)
    assert repo_jobs.get(db, "w-6")["pages_done"] == 1


def test_progress_publish_failure_does_not_duplicate_or_fail_page(db):
    job = build_job("w-7", 40)
    with patch("takeoff.workers.page_worker.vision_client.analyze", return_value=Measurement(10.0)), patch(
        "takeoff.workers.page_worker.progress.publish", side_effect=ProgressPublishError("sns down")
    ):
        row = run_job(db, "w-7", 40)
    assert row["status"] == "complete"
    assert row["pages_done"] == 40
    assert row["pages_failed"] == 0
    assert totals.measured_pages(db, "w-7") == 40
    assert totals.job_total(db, "w-7") == pytest.approx(400.0)
    assert repo_pages.count_by_status(db, "w-7") == {"done": 40}


def test_sheet_labels_and_rendered_bytes_are_unique_up_to_max_pages():
    assert render.sheet_label(1) == "A-01"
    assert render.sheet_label(150) == "B-51"

    job = build_job("w-500", 500)
    seen_labels = {}
    seen_bytes = {}
    for page_no in range(1, 501):
        lbl = render.sheet_label(page_no)
        assert not lbl.endswith("-00"), f"page {page_no} produced zero-indexed label {lbl}"
        assert lbl not in seen_labels, f"page {page_no} collided with page {seen_labels[lbl]} on {lbl}"
        seen_labels[lbl] = page_no
        if page_no % render.CORRUPT_EVERY != 0:
            data = render.render_page(job, page_no).data
            assert data not in seen_bytes, f"page {page_no} rendered same bytes as page {seen_bytes[data]}"
            seen_bytes[data] = page_no



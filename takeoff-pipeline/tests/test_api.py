from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from takeoff.api import app
from takeoff.core.errors import NotFound, ValidationError
from takeoff.core.models import Measurement
from takeoff.storage.db import Database
from takeoff.workers import handler


def test_submit_then_poll_to_completion(db):
    with patch("takeoff.workers.page_worker.vision_client.analyze", return_value=Measurement(12.5)), patch(
        "takeoff.workers.page_worker.progress.publish"
    ):
        body = app.submit_job(db, {"job_id": "api-1", "total_pages": 6})
        assert body["status"] == "running"
        assert body["created_at"].endswith("Z")
        final = app.wait(db, "api-1")
    assert final["status"] == "complete"
    assert final["progress_pct"] == 100.0
    totals = app.get_totals(db, "api-1")
    assert totals["measured_pages"] == 6
    assert totals["total"] == pytest.approx(75.0)


def test_submit_is_idempotent_per_job_id(db):
    with patch("takeoff.workers.page_worker.vision_client.analyze", return_value=Measurement(1.0)), patch(
        "takeoff.workers.page_worker.progress.publish"
    ):
        first = app.submit_job(db, {"job_id": "api-2", "total_pages": 3})
        second = app.submit_job(db, {"job_id": "api-2", "total_pages": 3})
        app.wait(db, "api-2")
    assert first["job_id"] == second["job_id"]


def test_unknown_job_is_not_found(db):
    with pytest.raises(NotFound):
        app.get_job(db, "nope")


def test_bad_scale_is_rejected(db):
    with pytest.raises(ValidationError):
        app.submit_job(db, {"job_id": "api-3", "total_pages": 3, "scale": 50})


def test_created_at_matches_utc_wall_clock(db):
    now_utc = datetime.now(timezone.utc)
    with patch("takeoff.workers.page_worker.vision_client.analyze", return_value=Measurement(1.0)), patch(
        "takeoff.workers.page_worker.progress.publish"
    ):
        body = app.submit_job(db, {"job_id": "api-tz", "total_pages": 1})
        app.wait(db, "api-tz")
    parsed = datetime.fromisoformat(body["created_at"].replace("Z", "+00:00"))
    assert abs((parsed - now_utc).total_seconds()) < 5.0


def test_lambda_handler_runs_without_explicit_gate(db):
    from takeoff.api.schemas import build_job
    from takeoff.storage import repo_jobs

    repo_jobs.create(db, build_job("lam-1", 2))
    with patch("takeoff.workers.page_worker.progress.publish"):
        res = handler.lambda_handler({"job_id": "lam-1", "total_pages": 2, "page_no": 1}, None, db)
    assert res["job_id"] == "lam-1"
    assert res["page_no"] == 1
    assert res["area_sqft"] > 0


def test_status_cache_does_not_leak_across_databases():
    db1 = Database()
    db2 = Database()
    try:
        with patch("takeoff.workers.page_worker.vision_client.analyze", return_value=Measurement(5.0)), patch(
            "takeoff.workers.page_worker.progress.publish"
        ):
            app.submit_job(db1, {"job_id": "shared-id", "total_pages": 2})
            app.wait(db1, "shared-id")
            assert app.get_job(db1, "shared-id")["total_pages"] == 2

            app.submit_job(db2, {"job_id": "shared-id", "total_pages": 4})
            got = app.get_job(db2, "shared-id")
            app.wait(db2, "shared-id")
            assert got["total_pages"] == 4
    finally:
        db1.close()
        db2.close()


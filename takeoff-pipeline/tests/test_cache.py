import pytest

from takeoff.api.schemas import build_job
from takeoff.cache import memo
from takeoff.cache.ttl import TTLCache
from takeoff.core.models import Measurement
from takeoff.reporting import totals
from takeoff.scheduler.orchestrator import run_job
from takeoff.services import vision
from takeoff.workers import render


def test_ttl_cache_expires():
    now = [100.0]
    cache = TTLCache(ttl_s=1.0, clock=lambda: now[0])
    cache.put("k", "v")
    assert cache.get("k") == "v"
    now[0] += 1.5
    assert cache.get("k") is None


def test_memo_round_trip():
    job = build_job("c-1", 10)
    page = render.render_page(job, 3)
    key = memo.key_for(job, page)
    assert memo.get(key) is None
    memo.put(key, Measurement(42.0))
    assert memo.get(key).area_sqft == 42.0
    assert memo.stats() == {"hits": 1, "misses": 1, "size": 1}


def test_memo_key_is_stable_for_a_re_upload():
    first = build_job("c-2", 10)
    again = build_job("c-3", 10)
    page = render.render_page(first, 7)
    assert memo.key_for(first, page) == memo.key_for(again, page)


def test_memo_key_differs_across_scales():
    first = build_job("c-4", 10, scale=48, sheet_size="ARCH_D")
    other = build_job("c-5", 10, scale=96, sheet_size="ARCH_D")
    assert first.fingerprint != other.fingerprint
    p1 = render.render_page(first, 7)
    p2 = render.render_page(other, 7)
    assert memo.key_for(first, p1) != memo.key_for(other, p2)


def test_run_job_does_not_reuse_memo_across_scales(db):
    run_job(db, "m-48", 10, scale=48, sheet_size="ARCH_D")
    run_job(db, "m-96", 10, scale=96, sheet_size="ARCH_D")
    j96 = build_job("m-96", 10, scale=96, sheet_size="ARCH_D")
    expected_96 = sum(vision.analyze_page(render.render_page(j96, p).data)["area_sqft"] for p in range(1, 11))
    assert totals.job_total(db, "m-96") == pytest.approx(expected_96)
    assert memo.stats()["hits"] == 0


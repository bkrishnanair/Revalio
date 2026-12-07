"""Per-page worker.

One invocation handles one page: render it, measure it, store the result,
advance the job counter, publish a progress event, mark the page done.
Raises on any failure; the scheduler decides whether to retry.
"""

from ..cache import memo
from ..config import flags
from ..core.errors import ProgressPublishError
from ..services import vision_client
from ..storage import repo_pages, repo_results
from ..util.logging import get_logger
from . import progress, render

log = get_logger("worker")


def process_page(db, ctx):
    job = ctx.job
    repo_pages.bump_attempts(db, job.job_id, ctx.page_no)

    page = render.render_page(job, ctx.page_no)

    measurement = None
    key = None
    if flags.MEASUREMENT_CACHE:
        key = memo.key_for(job, page)
        measurement = memo.get(key)
    if measurement is None:
        measurement = vision_client.analyze(page, ctx.gate)
        if key is not None:
            memo.put(key, measurement)

    stored, pages_done, total_pages = repo_results.record_page_done(
        db, ctx.receipt, job.job_id, ctx.page_no, measurement.area_sqft, measurement.source
    )

    if stored:
        try:
            progress.publish(job.job_id, ctx.page_no, pages_done, total_pages)
        except ProgressPublishError as exc:
            log.warning("progress publish failed for %s/%s: %s", job.job_id, ctx.page_no, exc)

    log.debug("page %s/%s done (attempt %s)", job.job_id, ctx.page_no, ctx.attempt)
    return measurement

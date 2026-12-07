import sqlite3

from ..core import clock


def record(db, receipt, job_id, page_no, area_sqft, source="vision"):
    """Store a page result. Returns True if this call stored a new row,
    False if the receipt or (job_id, page_no) had already been recorded."""
    try:
        db.execute(
            "INSERT INTO results (receipt, job_id, page_no, area_sqft, source) "
            "VALUES (?, ?, ?, ?, ?)",
            (receipt, job_id, page_no, area_sqft, source),
        )
        return True
    except sqlite3.IntegrityError:
        return False


def record_page_done(db, receipt, job_id, page_no, area_sqft, source="vision"):
    """Atomically store a page result and advance job/page progress once."""
    with db.tx() as cur:
        cur.execute(
            "INSERT OR IGNORE INTO results (receipt, job_id, page_no, area_sqft, source) "
            "VALUES (?, ?, ?, ?, ?)",
            (receipt, job_id, page_no, area_sqft, source),
        )
        stored = cur.rowcount == 1
        if stored:
            cur.execute(
                "UPDATE jobs SET pages_done = pages_done + 1, updated_at = ? WHERE job_id = ?",
                (clock.stamp(), job_id),
            )
            cur.execute(
                "UPDATE pages SET status = 'done' WHERE job_id = ? AND page_no = ?",
                (job_id, page_no),
            )
        pages_done, total_pages = cur.execute(
            "SELECT pages_done, total_pages FROM jobs WHERE job_id = ?", (job_id,)
        ).fetchone()
    return stored, pages_done, total_pages


def rows(db, job_id):
    return db.query(
        "SELECT page_no, area_sqft FROM results WHERE job_id = ? ORDER BY page_no", (job_id,)
    )


def count(db, job_id):
    return db.query_one("SELECT COUNT(*) FROM results WHERE job_id = ?", (job_id,))[0]


def sum_area(db, job_id):
    return db.query_one(
        "SELECT COALESCE(SUM(area_sqft), 0) FROM results WHERE job_id = ?", (job_id,)
    )[0]

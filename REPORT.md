# Takeoff Pipeline Investigation Report (Part 1)

## Executive Summary

The complaints map to a cluster of interacting defects rather than a single bug:

- **Why numbers felt off (especially on large accounts):** Three independent defects corrupted measurements silently without tripping ops alerts:
  1. Per-attempt delivery receipts combined with post-write `progress.publish` failures (4% per page) caused retried pages to be inserted multiple times into `results`, inflating totals and corrupting `pages_done`.
  2. `schemas.set_fingerprint` omitted `scale`, causing different-scale plan sets with matching `sheet_size` and `total_pages` to collide in the 1-hour measurement memo cache.
  3. `render.sheet_label` mixed `// 100` and `% 99`, colliding pages `199, 299, 399, 499` onto `100, 200, 300, 400` and sending duplicate drawings to the vision service.
- **Why mornings were slow while other times were fine:** The config release placed `shared_gate = true` under `[vision]` instead of `[flags]`. Because `flags.SHARED_GATE` stayed `False`, each job ran with its own 10-call gate rather than a shared 10-call gate. Single jobs stayed under the 10-call service cap; concurrent morning jobs exceeded it and hit bursts of 429 throttling and retries.
- **Why large jobs with corrupt pages hung:** `completion.is_settled` checked `pages_done == total_pages`, ignoring `pages_failed` and overshoots, stalling jobs >= 97 pages for the full 20s timeout and marking them `stuck`.
- **Additional findings:** Stored row timestamps used naive `America/Chicago` time while the API serializer blindly appended `Z` (6 hours off UTC); `handler.lambda_handler` crashed when `gate` was omitted; `_status_cache` leaked across `Database` instances; and `Database.close()` closed SQLite without holding its connection lock.

---

## Ranked Findings

### 1. Non-idempotent receipts and unguarded progress failures double-count pages and corrupt completion (Critical)

**Files:** `takeoff/core/ids.py`, `takeoff/core/models.py`, `takeoff/storage/db.py`, `takeoff/storage/migrations.py`, `takeoff/storage/repo_results.py`, `takeoff/workers/page_worker.py`, `tests/test_worker.py`

**Reproduce & Before/After:**
- Command (single-job 50-page probe, `random.seed(7)`):
  ```bash
  cd takeoff-pipeline && ../.venv/bin/python - <<'EOF'
  import random; from takeoff.storage.db import Database
  from takeoff.scheduler.orchestrator import run_job
  from takeoff.storage import repo_results
  random.seed(7); db = Database()
  row = run_job(db, "j50-dup", 50)
  print(row["status"], row["pages_done"], repo_results.rows(db, "j50-dup")[:3], len(repo_results.rows(db, "j50-dup")))
  EOF
  ```
- **Before:** `status=stuck`, `pages_done=53`, `row_count=53`, duplicate pages `{27: 3, 46: 2}`, `page_statuses={'done': 50}`, `progress.failed=3`, `page.retry=3`.
- **After:** `status=complete`, `pages_done=50`, `row_count=50`, `total_diff=0.0`, `vision.ok=50`, `progress.published=47`, `progress.failed=3`.
- Targeted tests (`tests/test_worker.py`, `tests/test_storage.py`):
  - `test_receipts_are_idempotent_across_deliveries`: before `'5ef844eedace92e64b07b42a' != '0b1284d11d49d8f5953838f9'` (failed); after equal (24 chars, passed).
  - `test_duplicate_page_delivery_does_not_double_count`: before `repo_results.count == 2` (failed); after `1` row, `25.0` total, `pages_done == 1` (passed).
  - `test_progress_publish_failure_does_not_duplicate_or_fail_page`: before `status == 'stuck'` after 20.0s timeout (failed); after `status == 'complete'`, `pages_done == 40`, `measured_pages == 40`, `total == 400.0` (passed).
  - `test_duplicate_job_page_is_not_stored_twice_even_with_distinct_receipts`: before returned `True` on second distinct receipt (failed); after returned `False`, `count == 1` (passed).

**Fix:**
1. Key `ids.receipt(job_id, page_no, invocation_id=None)` solely by `(job_id, page_no)` so retries collide on the primary key instead of creating new rows.
2. Add `UNIQUE (job_id, page_no)` to `results` in `db.SCHEMA` and migration `6` in `migrations.py`.
3. Add `repo_results.record_page_done` to run `INSERT OR IGNORE INTO results`, increment `jobs.pages_done`, and update `pages.status = 'done'` inside a single `db.tx()` transaction when `cur.rowcount == 1`.
4. Catch `ProgressPublishError` in `page_worker.process_page` after commit and log a warning so an SNS outage never triggers duplicate retries or marks an already-committed page failed.
5. Replaced `test_receipts_are_unique_per_invocation` with `test_receipts_are_idempotent_across_deliveries`. The original test asserted that two deliveries of the same page produce distinct receipts so the second delivery is not dropped; that inverted the purpose of `receipt` documented in `ids.py` ("make the at-least-once delivery from the orchestrator safe to store") and was the exact mechanism allowing retries to double-count pages.

**Why it manifests this way:**
`handler.invoke` mints a new `invocation_id` per attempt. In `page_worker.process_page`, `repo_results.record` and `repo_jobs.increment_done` committed before `progress.publish`, which raises `ProgressPublishError` (`TransientError`) on 4% of calls. Retrying minted a new `receipt`, inserting another row into `results` and bumping `pages_done` again. On 5–8 page sets, 4% rarely triggered (and when it did, an extra `increment_done` could even push `pages_done` to `total_pages` early while another page was still in flight—observed in an initial 50-page run as `vision.ok=49, pages_done=50, status=complete`—keeping dashboards green). On 100–500 page sets, expected progress failures rise to 4–20 per job, inflating totals and either finishing early with missing pages or overshooting `total_pages` into `stuck`. The existing tests missed it because `test_api.py`, `test_scheduler.py`, and `test_worker.py` all mocked `progress.publish` and because `test_receipts_are_unique_per_invocation` explicitly codified the broken behavior.

---

### 2. Cross-scale memo cache poisoning (Critical)

**Files:** `takeoff/api/schemas.py`, `takeoff/cache/memo.py`

**Reproduce & Before/After:**
- Command: `../.venv/bin/python -m pytest tests/test_cache.py -v`
- **Before:** `test_memo_key_differs_across_scales` showed `scale=48` and `scale=96` (both 10-page `ARCH_D`) produced identical fingerprint `c5c497bf66c8ceed`. In `test_run_job_does_not_reuse_memo_across_scales`, `m-96` returned `2637.76` sq ft (from `m-48`'s memo entries) instead of `1997.31` sq ft (+32.1% / `+640.45` sq ft error; `3007.44` when combined with Defect 1 on baseline `dc7ad3a`). In Probe B (4 concurrent 80-page jobs at scales `24, 48, 72, 96`), `vision.ok` was only `122` out of `320` pages.
- **After:** Distinct fingerprints and memo keys; `m-96` returned `1997.31` sq ft (`memo.stats()["hits"] == 0`), and Probe B executed `vision.ok=320` with `0.000000` area error across all four jobs.

**Fix:**
Included `scale` (and normalized `sheet_size.upper()`) in `schemas.set_fingerprint(sheet_size, total_pages, scale=48)` and passed `scale` from `build_job`. Also included `page.sheet_size` and `page.scale` in `memo.key_for(job, page)` so direct `Job(...)` constructions without `build_job` cannot collide either.

**Why it manifests this way:**
`render.render_page` derives page bytes from `(sheet_size, scale, label)`, and `vision.analyze_page` computes area from those bytes, so changing `scale` produces completely different areas. Because `set_fingerprint` dropped `scale`, any two jobs with matching `sheet_size` and `total_pages` within the 1-hour `measurement_ttl_s = 3600` window shared memo keys. Larger accounts hit this far more often because they submit multiple plan sets and scale revisions inside an hour on standard sheet sizes (`ARCH_D`), and cache hit metrics looked normal to ops. `test_cache.py::test_memo_key_is_stable_for_a_re_upload` only tested the default `scale=48`.

---

### 3. Mixed-radix off-by-one collision in `render.sheet_label` (High)

**Files:** `takeoff/workers/render.py`

**Reproduce & Before/After:**
- Command: `../.venv/bin/python -m pytest tests/test_worker.py::test_sheet_labels_and_rendered_bytes_are_unique_up_to_max_pages -v`
- **Before:** Failed at page 99 (`A-00`). Across pages `1..500`, five pages produced `-00` labels (`99: A-00`, `198: B-00`, `297: C-00`, `396: D-00`, `495: E-00`) and four pairs produced identical rendered bytes (`(199, 100, 'B-01')`, `(299, 200, 'C-02')`, `(399, 300, 'D-03')`, `(499, 400, 'E-04')`).
- **After:** Zero `-00` labels, zero byte collisions across all `1..500` pages, while preserving `sheet_label(1) == "A-01"` and `sheet_label(150) == "B-51"`.

**Fix:**
Set `SHEETS_PER_SERIES = 99` and computed 0-based `idx = page_no - 1` before dividing (`idx // SHEETS_PER_SERIES`) and taking modulus (`(idx % SHEETS_PER_SERIES) + 1`), matching the 2-digit `01..99` numbering and documented examples (`1 -> A-01`, `150 -> B-51`).

**Why it manifests this way:**
Advancing the series letter with `page_no // 100` while wrapping sheet numbers with `page_no % 99` caused the letter and numeric divisors to drift by 1 every series. Sets under 199 pages never collide (`A-01..A-98`, `A-00`, `B-01..B-98`, `B-00`), so only large accounts uploading >= 199-page plan sets received duplicate measurements on pages 199, 299, 399, and 499. `test_worker.py::test_render_is_stable_for_the_same_page` only checked `page_no = 4` on a 10-page job.

---

### 4. Misplaced `shared_gate = true` in `settings.toml` causes morning 429 throttling (High)

**Files:** `takeoff-pipeline/settings.toml`, `takeoff/config/defaults.py`, `takeoff/config/flags.py`

**Reproduce & Before/After:**
- Command: `../.venv/bin/python -m pytest tests/test_config.py::test_repo_settings_enables_shared_gate tests/test_scheduler.py::test_concurrent_jobs_share_vision_gate -v`
- **Before:** `s.flags.shared_gate` evaluated to `False` (while `s.vision.shared_gate` was `True`). Running 4 concurrent jobs (`31, 32, 33, 34` pages) yielded `vision.SERVICE.throttled_count = 143` (`118` in the combined baseline run). On Probe B (4 concurrent 80-page jobs), `throttled_count = 113`, `page.retry = 127`, `elapsed = 20.025s`.
- **After:** `s.flags.shared_gate` is `True`; 4 concurrent jobs hit `throttled_count = 0`, `peak_in_flight = 10`; Probe B finished in `0.135s`.

**Fix:**
Moved `shared_gate = true` from `[vision]` to `[flags]` in `settings.toml`, and changed the fallback default in `defaults.py` and `flags.py` from `False` to `True` (still overridable via `[flags].shared_gate` or `TAKEOFF_FLAGS__SHARED_GATE`).

**Why it manifests this way:**
This directly explains both the "config and plumbing" release note and "slow some mornings and fine other times." Because `defaults.py` documents open sections ("ops can add keys ahead of the code that reads them"), putting `shared_gate = true` under `[vision]` raised no error while leaving `[flags].shared_gate` at `False`. `dispatcher.gate_for` fell back to `limiter.local(10, ...)` per job. Any job running alone stayed at <= 10 concurrent calls (`0` throttles); when multiple estimators ran jobs concurrently on busy mornings, total in-flight calls reached `10 * N` against `vision.MAX_CONCURRENT = 10`, triggering 429s, exponential backoff retries, latency spikes, and retry exhaustion under heavy contention. Existing tests ran single jobs sequentially.

---

### 5. Job completion ignores `pages_failed` and stalls jobs >= 97 pages (High)

**Files:** `takeoff/scheduler/completion.py`, `takeoff/scheduler/dispatcher.py`, `takeoff/storage/repo_pages.py`

**Reproduce & Before/After:**
- Command: `../.venv/bin/python -m scripts.run_job --pages 120 --scale 48` (plus `tests/test_scheduler.py::test_corrupt_page_settles_job_instead_of_hanging`)
- **Before:** `completion.is_settled({"pages_done": 119, "pages_failed": 1, "total_pages": 120})` returned `False`. `scripts.run_job --pages 120 --scale 48` printed `status=stuck  pages=120  done=119  failed=1  elapsed: 20.01s`.
- **After:** `is_settled` returned `True`; `scripts.run_job --pages 120 --scale 48` printed `status=complete  pages=120  done=119  failed=1`, `total area: 27,209.57 sq ft over 119 measured pages`, `elapsed: 0.05s`.

**Fix:**
Updated `completion.is_settled` to `(row["pages_done"] + row["pages_failed"]) >= row["total_pages"]`, and added `repo_pages.mark_failed` so setting `pages.status = 'failed'` (guarded by `WHERE status = 'pending'`) and incrementing `jobs.pages_failed` happen in one transaction.

**Why it manifests this way:**
Every 97th page (`CORRUPT_EVERY = 97`) raises `RenderError`, a `PermanentError`. Sets with < 97 pages had `pages_failed == 0`, and unit tests only ran 3–8 pages through `run_job` (or called `dispatcher.run_page` directly without `wait_for_settle`). Sets >= 97 pages settled with `pages_done < total_pages`, spinning until `completion_timeout_s = 20.0` expired. In production before fixing Defect 1, duplicate `pages_done` bumps from `progress.publish` retries sometimes masked this by pushing `pages_done` back up to `total_pages`.

---

### 6. Regional naive timestamps labeled as UTC, plus API/DB thread-safety hardening (Medium)

**Files:** `takeoff/core/clock.py`, `takeoff/api/serializers.py`, `takeoff/workers/handler.py`, `takeoff/api/app.py`, `takeoff/storage/db.py`

**Reproduce & Before/After:**
- Command: `../.venv/bin/python -m pytest tests/test_api.py -v`
- **Before:**
  - `test_created_at_matches_utc_wall_clock`: stored `2026-12-07T10:56:54` (`America/Chicago`) and serialized it as `2026-12-07T10:56:54Z` — a `21600.58s` (6 hour) skew from UTC.
  - `test_lambda_handler_runs_without_explicit_gate`: raised `TypeError: 'NoneType' object does not support the context manager protocol` when `event` omitted `"gate"`.
  - `test_status_cache_does_not_leak_across_databases`: returned `total_pages=2` from `db1` when querying `db2` (`assert 2 == 4`); also exposed an unlocked `Database.close()` race causing a SQLite segfault when closing while a background worker thread queried the connection.
- **After:** All 3 tests passed (`created_at` within `< 5.0s` of UTC, `lambda_handler` defaults to `limiter.shared`, `_status_cache`/`_runs` keyed by `(id(db), job_id)`, `Database.close()` acquires `self._lock`, and `submit_job` catches `sqlite3.IntegrityError` on concurrent duplicate submissions).

**Fix:**
Changed `clock.stamp()` to call the previously unused `utc_now()` (`%Y-%m-%dT%H:%M:%SZ`), normalized `Z` to `+00:00` and converted offsets to UTC in `serializers.iso_utc` (Python 3.8 compatible), defaulted `gate` in `handler.lambda_handler` when `None`, scoped `app._status_cache` and `app._runs` by `(id(db), job_id)`, and locked `Database.close()`.

**Why it manifests this way:**
`clock.wall_now()` intentionally formats regional time (`America/Chicago`) for CLI summaries (`reporting/summary.py`), while `clock.utc_now()` sat unused. `test_api.py` only checked `.endswith("Z")`, never comparing against UTC, and never exercised `handler.lambda_handler` without a pre-injected gate or multiple `Database` instances within `status_ttl_s = 0.25s`.

---

## Reproducing All Findings on Original vs. Fixed Code

Run all tests on the fixed codebase (`main`):

```bash
cd takeoff-pipeline
../.venv/bin/python -m pytest -v
```
Observed result: `40 passed in 0.58s`.

Run the same test suite against the unmodified baseline (`dc7ad3a`):

```bash
rm -rf /tmp/repro-baseline && mkdir -p /tmp/repro-baseline
git archive dc7ad3a takeoff-pipeline | tar -x -C /tmp/repro-baseline
cp takeoff-pipeline/tests/*.py /tmp/repro-baseline/takeoff-pipeline/tests/
cd /tmp/repro-baseline/takeoff-pipeline
/Users/bkrishna/dev/Revalio/.venv/bin/python -m pytest -v
```
Observed result: `13 failed, 27 passed in 40.61s` (all 13 new/updated assertions fail cleanly).

End-to-end multi-job verification on fixed code (4 concurrent jobs: 250p scale=48 `ARCH_D`, 250p scale=96 `ARCH_D`, 120p scale=48 `ARCH_E`, 200p scale=24 `ARCH_C`; 820 total pages including corrupt pages):
- Observed: `elapsed=0.334s`, `throttled=0`, `peak_in_flight=10`, all 4 jobs `status=complete`, `diff=0.00000000` against exact deterministic areas.

---

## Ruled Out

- **`takeoff/core/units.py` & `takeoff/api/serializers.py::totals_body`:** Checked `SQM_PER_SQFT = 0.09290304` (`0.3048 ** 2` exact), `display.units = "sqft"` (identity in `convert`), `decimals = 2`, and IEEE-754 double summation over 500 pages (`< 1e-10` error vs `0.01` rounding). Not a bug.
- **`takeoff/storage/repo_jobs.py::increment_done` / `increment_failed`:** Read-modify-write inside `with db.tx()` holds `Database._lock` (`RLock`) over the whole SQLite transaction. `test_increment_done_is_exact_under_contention` (32 threads x 25 updates = 800) passes deterministically (`800`). Safe locally (though DynamoDB requires atomic `ADD` — see Cloud Migration Notes).
- **`takeoff/workers/render.py` (`CORRUPT_EVERY = 97`):** Intentionally models unrenderable PDF pages per `README.md`; `dispatcher.run_page` stops without retrying on `PermanentError` (`invoke.call_count == 1` in `test_permanent_errors_are_not_retried`).
- **`takeoff/cache/ttl.py::TTLCache`:** Locking and expiration (`now >= expires_at`) are sound (`test_ttl_cache_expires` passes). `status_ttl_s = 0.25` only affects polling `GET /jobs/{id}` and never alters `get_totals`.
- **`takeoff/services/limiter.py`:** `Gate` (`BoundedSemaphore`) and `limiter.shared` enforce capacity (`test_gate_bounds_concurrency` peaks at 3; `test_shared_returns_the_same_gate_for_the_same_name` returns identical gate). With `SHARED_GATE = True`, `vision.SERVICE.peak_in_flight` capped at `10` with `0` throttles.
- **`takeoff/core/retry.py` & `takeoff/scheduler/backoff.py`:** `range(1, 5)` yields 4 attempts with capped exponential backoff and jitter (`[0.1, 0.2, 0.4, 0.5, 0.5, 0.5]` in `test_backoff_grows_and_is_capped`).
- **`takeoff/scheduler/legacy_runner.py` & `takeoff/util/compat.py`:** `legacy_runner` shares the `pages_done == total_pages` check and has an unused `_bump_done`, but `flags.LEGACY_RUNNER` is `False` (marked `Do not extend`) and `compat.py` is unimported. Neither executes in normal operation.
- **`takeoff/services/vision.py`:** Untouched external model; deterministic output for identical `page_bytes` across timeouts and retries (`diff = 0.0` across 820 pages).

---

## Customer Success Note

> Hi team — here is an update you can share directly with the accounts that reached out:
>
> We investigated the measurement discrepancies and intermittent morning slowdowns you reported, and we found and fixed the underlying issues:
>
> 1. **Accurate totals on large plan sets:** Two separate issues could affect measurements on larger uploads. First, when a progress-bar notification failed intermittently while saving a page, the system retried that page and accidentally counted it more than once (and on very large sets of 199+ pages, a page-numbering bug also caused a handful of later sheets to re-measure an earlier sheet). Second, when two plan sets of the same paper size and page count were uploaded at different drawing scales within an hour, our short-term cache could reuse measurements from the first scale. We fixed the page deduplication, sheet numbering, and scale-aware caching so every page in a set is measured once at its actual scale.
> 2. **Consistent speed during peak morning hours:** A configuration change from our recent plumbing release was placed in the wrong section, preventing jobs from sharing the measurement service's concurrency limit. Individual uploads ran fine, while overlapping morning jobs tripped rate limits and retried repeatedly. That setting is now active, and concurrent uploads queue smoothly without rate-limit slowdowns.
> 3. **Handling damaged pages cleanly:** Sets with damaged or unreadable pages previously stalled at the end of processing instead of completing with a count of failed pages. Those jobs now finish immediately and report any unreadable pages accurately.
>
> **Can you trust your next takeoff number?** Yes. Going forward, each page is stored at most once per job and keyed by its actual scale and sheet identity. If you want us to re-verify any specific plan set you ran over the past month — especially multi-scale uploads or sets over 97 pages — send over the job IDs or upload again and the new run will compute clean totals.

---

## Confidence, Suspicions, Next Checks, and Falsification Criterion

- **Confidence:** High (~90%) that we found every active defect in the local reproduction (`takeoff-pipeline/`), because every clause of the customer complaint ("numbers feel off" on large accounts, "slow some mornings and fine other times", "ops dashboards green", "config and plumbing release"), every broken test/comment clue (`test_receipts_are_unique_per_invocation`, `set_fingerprint` vs `README.md`, `sheet_label` docstring vs math, `clock.utc_now`), and an end-to-end 820-page multi-scale concurrent stress run all reconcile with `0.0` discrepancy.
- **Suspected / Not proven locally:**
  1. In production DynamoDB, `repo_jobs.increment_done` / `increment_failed` use read-then-write (`SELECT` then `UPDATE`); locally SQLite's `RLock` masks this, whereas in production Lambda + DynamoDB concurrent writes without `ADD` or `TransactWriteItems` *would* drop increments and leave jobs stuck.
  2. In `takeoff/api/app.py`, `submit_job` returns the existing row if a `job_id` already exists without validating that `(total_pages, scale, sheet_size)` match; if a client ever reuses a `job_id` for a different plan set, it silently receives the earlier job.
  3. `legacy_runner.py` (if ever toggled back on via `LEGACY_RUNNER=true`) still has `pages_done == total_pages` and unguarded `pages` state; left untouched per its `Do not extend` note.
- **What to look at next in production:** Query production `results` in DynamoDB/SQLite replica for `(job_id, page_no)` groups with `COUNT(*) > 1` over the past 30 days to identify affected customer jobs for backfill, inspect SSM Parameter Store paths (`/flags/shared_gate` vs `/vision/shared_gate`), and verify production worker writes use conditional `PutItem` / `TransactWriteItems`.
- **Observation that would change this diagnosis:** If querying production `results` over the last month showed **zero** duplicate `(job_id, page_no)` rows and **zero** cross-scale memo collisions on affected customer jobs while totals were still wrong, that would prove the local defects were not the production root cause and point instead to PDF rasterization (`render.py` equivalent), scale metadata parsing from real PDFs, or an upstream change in the external Vision service itself.

---

## Cloud / Per-Page Lambda Architecture Notes (Part 2 Follow-up)

### Enforcing the Account-Wide 10-Call Vision Limit Across Jobs and Environments

Step Functions `Map` `MaxConcurrency` only bounds concurrency within a single execution; multiple concurrent jobs plus staging/backfill environments would still exceed the shared 10-call limit.

Two production options (in order of preference):

1. **Centralized SQS queue + Step Functions `.waitForTaskToken` + single throttled Vision caller Lambda:**
   Every workflow (all jobs and all environments sharing the Vision account quota) sends `{task_token, rendered_page_ref}` to one shared SQS queue. A single Vision-caller Lambda consumes that queue with `MaximumConcurrency = 10` on its SQS event source mapping (and `ReservedConcurrentExecutions = 10`), calls the Vision service, and calls `states:SendTaskSuccess` / `SendTaskFailure` with the token. Because no worker polls or holds a Lambda slot while queued, this enforces `<= 10` concurrent calls globally with zero idle Lambda cost and zero 429 thrashing.
2. **DynamoDB distributed token/lease table (if calls must stay synchronous):**
   As noted in `limiter.py`, a DynamoDB table holding 10 slot items (`slot_0..slot_9`) with `expires_at` TTL and conditional `UpdateItem` (`attribute_not_exists(owner) OR expires_at < :now`) bounds total concurrency across Lambdas and environments, releasing via conditional delete (`owner = :lease_token`). Downside: callers still burn Lambda compute or Step Functions Wait loops while waiting for a slot under burst load.

### Local Fixes Requiring a Different Mechanism in Per-Page Lambdas

| Local Mechanism | Why Local Version Fails Across Lambdas | Production Replacement |
| --- | --- | --- |
| `limiter.shared` (`BoundedSemaphore`) | Process-local memory; each Lambda container has its own memory space | Centralized SQS + TaskToken caller with `MaximumConcurrency = 10`, or DynamoDB slot-lease table |
| `memo.py` (`TTLCache` dict) | Only hits within a single warm container; zero sharing across concurrent Lambdas or jobs | DynamoDB memo table with TTL attribute (or ElastiCache/Redis) keyed by `(sheet_size, scale, total_pages, page_no)` |
| `db.tx()` around `record_page_done` & `mark_failed` | SQLite single-process `RLock` does not exist across Lambdas | DynamoDB `TransactWriteItems`: conditional `PutItem` on `results` (`attribute_not_exists(job_id) AND attribute_not_exists(page_no)`), conditional `UpdateItem` on `pages` (`status = :pending`), and atomic `ADD pages_done :one` on `jobs` |
| `completion.wait_for_settle` polling + `app._runs` / `_status_cache` | In-process thread tracking and polling hit API Gateway's 29s limit and break across containers | Step Functions `Map` tracks all iterations natively and invokes a finalizer Lambda on `Map` completion (or `TransactWriteItems` conditional status flip) |
| **Unchanged across Lambdas** | Already stateless / deterministic | Deterministic `(job_id, page_no)` key, `scale` in `set_fingerprint`, fixed `sheet_label`, UTC `clock.stamp()`, best-effort `progress.publish` |

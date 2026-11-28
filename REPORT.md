# VOIZ Pacer Incident — Part A: Diagnose

**Incident:** INC-2411 — Lender A collections campaign, 24-Nov-2026  
**Scope:** Part A diagnosis only. No application or infrastructure source code was changed.

## 1. Executive Summary

The primary confirmed cause of throughput collapse is an unhandled dial timeout in `pacer/dispatcher.py`. The dispatcher acquires a slot, marks a borrower `in_progress`, and awaits `asyncio.wait_for()`. A timeout is not caught by its `RateLimited` or `TelephonyError` handlers. There is no `finally` cleanup, so the worker logs the exception without releasing the slot or repairing borrower and attempt state.

All four saved runs ended with **40 stuck borrowers**, matching the configured **40 slots**.

Other defects compound the incident: schedulers read due borrowers without atomically claiming them; queue-watermark checks race; dispatch does not revalidate eligibility; 429 responses consume attempts and are immediately retried; the calling-window check permits the entire 19:00 hour; and dispatcher logs expose borrower PII.

Terraform also configures public RDS access, wildcard IAM permissions, an ineffective health check, short task shutdown, and no CloudWatch log retention.

Seed 42 recorded 22 out-of-window dials, including three in the 20:00 hour. The exact path for those three events is not proven by the inspected evidence.

## 2. Environment and Baseline Results

The simulator was executed locally on Windows using Python 3.13.5 and the project's virtual environment. The existing test suite passed: **6 passed**.

The simulator uses an in-memory `asyncio.Queue` and SQLite stand-ins, not live SQS or RDS. The README warns that results vary because simulated time uses a real-time clock.

| Metric | Default | Seed 7 | Seed 42 | 3 replicas, 5% hang |
|---|---:|---:|---:|---:|
| Borrowers | 8,000 | 8,000 | 8,000 | 8,000 |
| Dials placed | 2,172 | 1,968 | 2,036 | 543 |
| Vendor 429s | 777 | 375 | 271 | 177 |
| Reached RPC | 564 | 533 | 519 | 144 |
| PTP borrowers | 242 | 222 | 204 | 56 |
| Never dialed | 7,200 | 7,201 | 7,283 | 7,794 |
| Stuck `in_progress` | 40 | 40 | 40 | 40 |
| Duplicate dials <10 min | 77 | 108 | 151 | 4 |
| Dials after PTP | 263 | 206 | 243 | 58 |
| Borrowers over attempt cap | 195 | 128 | 273 | 0 |
| Out-of-window dials | 0 | 0 | 22 | 0 |
| Attempts burned without dial | 175 | 248 | 182 | 153 |
| Log lines containing phone numbers | 5,081 | 4,271 | 4,303 | 1,223 |

In the default run, hourly dials fell from 846 at 08:00 to 14 at 15:00. The latest dial was at 15:32 IST.

Seed 42 recorded three dials in the 20:00 hour, with the latest at 20:01:36 IST.

The non-default scenario used:

`--seed 1 --replicas 3 --hang-rate 0.05`

A later rerun produced different results, consistent with the README's variability warning. The saved JSON files are used as the reference results.

## 3. Incident Symptoms and Root Causes

### 3.1 Throughput Collapse and Stuck Borrowers

**Evidence:**
- `pacer/dispatcher.py:31-43` acquires a slot, marks the borrower `in_progress`, increments attempts, inserts an attempt, and awaits the vendor call.
- `pacer/dispatcher.py:44-58,70-79` handles `RateLimited` and `TelephonyError`, but not timeout exceptions. The worker only logs unexpected exceptions.
- `pacer/telephony.py:73-77` simulates a hung INVITE.
- `pacer/config.py` configures 40 slots and a 600-second dial timeout.

The timeout is not caught, and there is no `finally` block to release the slot or restore state.

The logs contain 40 `unhandled error` matches and 80 `TimeoutError` text matches (two occurrences per traceback).

**Root cause:** Timeout failures leak slots and leave borrowers `in_progress` and attempt rows unfinished. Forty such failures exhaust the configured 40-slot pool.

### 3.2 Duplicate Calls, Calls After PTP, and Attempt-Cap Violations

**Evidence:**
- `pacer/store.py:77-90`: `fetch_due()` performs a normal eligible-row SELECT instead of an atomic claim or lease.
- `pacer/scheduler.py:34-43`: each scheduler independently checks queue size before enqueueing. Concurrent checks can all pass before the queue is updated.
- `pacer/dispatcher.py:27-35`: checks only whether status is `in_progress`; it does not recheck terminal status, due time, attempt cap, or calling window before dialing.
- `infra/main.tf:25`: SQS visibility timeout is 60 seconds, while the dial timeout is 600 seconds.

The SQS configuration can permit message redelivery during a long call unless visibility is extended and processing is idempotent. The local queue does not simulate SQS redelivery.

The default run recorded:
- 77 duplicate dials.
- 263 dials after PTP.
- 195 borrowers over the attempt cap.

Seed 42 recorded 151 duplicate dials, 243 dials after PTP, and 273 borrowers over the attempt cap.

In the three-replica log, `sched-0`, `sched-1`, and `sched-2` each enqueue 200 borrowers. Queue depth rises beyond the configured watermark of 300 and later reaches 885.

This log belongs to the three-replica scenario, not the default run.

### 3.3 Calls Outside the Permitted Window

**Evidence:**
- `pacer/compliance.py:7-9` checks `window_start.hour <= now.hour <= window_end.hour`.
- `pacer/scheduler.py` checks the calling window before enqueueing.
- `pacer/dispatcher.py:27-35` does not perform a final compliance check before dialing.

The compliance function permits calls throughout the 19:00 hour because the upper bound is inclusive.

Seed 42 recorded 22 out-of-window dials. Default and seed 7 recorded zero.

The three dials in the 20:00 hour are not fully explained by the hour comparison alone. Clock or queue timing and the missing dispatch-time check are possible contributors, but the exact event sequence remains unproven.

**Policy assumption:** No new call should start at or after 19:00 IST. Compliance must clarify whether a call already active at 18:58 may continue beyond 19:00, for example, ending at 19:04.

### 3.4 Attempts Burned Without a Ring

**Evidence:**
- `pacer/dispatcher.py:33` increments attempts before vendor acceptance.
- `pacer/dispatcher.py:44-48` handles `RateLimited` by recording the outcome, scheduling a retry for the current time, and immediately re-enqueueing.
- `pacer/retry.py` implements linear backoff: 30, 60, and 90 minutes for successive attempts.

The 429 path bypasses normal backoff and does not refund the attempt.

The default run reports 777 vendor 429s and 175 attempts burned without a dial.

**Root cause:** Attempts are consumed before a call is accepted, and rate-limited requests are retried immediately.

### 3.5 Borrower PII in Logs

**Evidence:**
- `pacer/dispatcher.py:37-38,55,61` logs borrower name, full phone number, and amount due.
- `pacer/logging_utils.py:5-14` configures a file handler without a PII redaction filter.
- `infra/main.tf:68-70` does not configure CloudWatch log retention.

The default report found 5,081 log lines containing phone numbers. Seed 42 found 4,303.

The inspected logs contain borrower names, synthetic mobile numbers, and amounts. Actual values are intentionally not reproduced here.

**Root cause:** Sensitive borrower data is written directly to application logs without redaction or an appropriate retention policy.

### 3.6 ECS Scale-in and Health Checks

**Evidence:**
- `infra/main.tf:124-128` configures a health check using `exit 0`, which always succeeds.
- `infra/main.tf:116` sets `stopTimeout = 30`.
- `pacer/main.py:28-33` does not install a SIGTERM handler or implement graceful call draining in the inspected startup path.

CPU autoscaling changes the number of tasks, while each task receives `MAX_CONCURRENCY=40` and starts a scheduler by default.

These settings make interrupted calls during scale-in credible. The exact production termination sequence was not reproduced locally.

### 3.7 Database Exposure, Region, Backups, and Logs

**Evidence from `infra/main.tf`:**

- Lines 34-39 and 58: PostgreSQL ingress is open to `0.0.0.0/0`, and RDS is publicly accessible.
- Lines 14-16, 114, and 133: provider, ECR image, and CloudWatch logs use `us-east-1`.
- Lines 49-65: RDS is unencrypted, single-AZ, has zero backup retention, skips final snapshots, and has deletion protection disabled.
- Lines 68-70: CloudWatch log group has no retention period.

The US region is a confirmed configuration fact. Whether it breaches a lender or regulatory residency obligation must be checked against applicable contracts and legal requirements. Region choice alone does not prove a statutory violation.

## 4. Misleading Incident Claims

| Claim | Assessment | Evidence |
|---|---|---|
| "Nothing is stuck in the DB." | Contradicted by simulator state; production must be queried independently. | All four saved runs have 40 `in_progress` borrowers. Timeout cleanup is missing. |
| GLM/Langfuse p95 caused dial collapse. | Not supported by inspected simulator source. | Search of `pacer/` and `sim/` found no GLM, Langfuse, Gemini, OpenAI, or LLM references. Timeout and slot leakage reproduce offline. This does not rule out a separate production component. |
| Raise `max_concurrency` from 40 to 120. | Unsafe without global capacity and rate controls. | Vendor allows 30 starts per rolling minute. Per-task concurrency does not increase shared SIP capacity or vendor quota. |
| Green health checks prove tasks are healthy. | False assurance. | Configured health check is `exit 0`, which always succeeds. |

## 5. Additional Unreported Findings

1. **Slot release safety — `pacer/slots.py:15-27`:** No underflow guard; decrement occurs outside the condition lock. Double release can make `in_use` negative.

2. **Missing indexes — `pacer/store.py:16-36`:** No index for the due-borrower query pattern (`status`, `next_attempt_at`, `attempts`, `id`) or `call_attempts.borrower_id`.

3. **No crash-recovery lease — `pacer/store.py`:** No lease expiry or reaper for `in_progress`; a process crash can strand work.

4. **Docker context and image — `Dockerfile:1-5`:** Uses mutable `python:latest`, copies the entire build context, runs as root, and has no Docker `HEALTHCHECK`. A `.dockerignore` was created to exclude `.env`, virtual environments, logs, reports, Terraform state, and local artifacts.

5. **Configuration wiring — `pacer/main.py:21-33`:** `MAX_CONCURRENCY` changes slot capacity but not `workers`. Terraform injects `DB_URL`, `SQS_QUEUE_URL`, and `VENDOR_API_KEY`, which the inspected simulator startup path does not consume. These are simulator wiring gaps, not proof that the simulator connects to AWS.

6. **IAM — `infra/main.tf:73-110`:** Wildcard `Action="*"` and `Resource="*"`; task and execution roles are shared.

7. **ECS networking — `infra/main.tf:147-150`:** Public subnets and public IP assignment; no explicitly scoped task security group in the inspected service configuration.

8. **Test gaps — `tests/test_compliance.py`, `test_retry.py`, `test_slots.py`:** Six passing tests omit timeout cleanup, atomic claims, the 19:00 boundary, 429 attempt accounting, PII redaction, and concurrent scheduler behavior.

## 6. Evidence Limitations and Conclusion

The simulator uses in-memory queue and SQLite stand-ins. SQS and RDS findings come from Terraform, not live AWS.

`logs/pacer.log` contains three scheduler names, so it is not treated as a default two-replica log. Saved JSON files are used for baseline metrics. Results vary between runs. The seed-42 20:00 events are observed but not conclusively traced. No live AWS account or production database was accessed.

**Conclusion:** The strongest explanation for reproducible throughput collapse is timeout handling without slot and state cleanup. Non-atomic scheduling, incomplete dispatcher checks, 429 retry behavior, and weak calling-window enforcement explain borrower-safety failures. PII logging and Terraform configuration create separate privacy, security, resilience, and cost risks.

**Part A is diagnosis only. No Part B fixes are included.**
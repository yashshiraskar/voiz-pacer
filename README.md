# VOIZ Pacer — Platform Engineering Assessment

**Incident:** INC-2411 — Lender A Collections Campaign  
**Organization:** Predixion AI  
**Assessment Date:** November 2026  
**Focus:** Distributed Systems | Python | Async Processing | AWS | Terraform | Docker | Reliability Engineering

---

## 1. Project Overview

VOIZ Pacer is a campaign orchestration and call-dispatching service for AI-powered voice agents used by banks and NBFCs.

It determines:

- Which borrowers are eligible for a call.
- When a borrower can be contacted.
- How many calls can run concurrently.
- How frequently calls can be initiated.
- When failed calls should be retried.
- How borrower states and call attempts are maintained.

This assessment investigates **INC-2411**, a production incident in which a lender's collections campaign experienced duplicate calls, calls outside the permitted calling window, severe throughput degradation, vendor rate-limit errors, stranded borrower records, and exposure of borrower information in logs.

The objective was to reproduce the incident, identify root causes, implement and test corrective changes, harden the cloud infrastructure, and propose an architecture capable of supporting 50 lenders and approximately 500,000 dials per day.

## 2. Technology Stack

| Area | Technologies |
|---|---|
| Programming Language | Python 3.12 |
| Asynchronous Processing | asyncio |
| Testing | pytest |
| Database / State Management | SQLite in simulator; PostgreSQL in target infrastructure |
| Queueing | asyncio.Queue in simulator; Amazon SQS in target infrastructure |
| Cloud Infrastructure | AWS ECS Fargate, RDS, SQS, CloudWatch |
| Infrastructure as Code | Terraform |
| Containerization | Docker |
| Security | AWS IAM, KMS, Secrets Manager, Security Groups |
| Simulation | Custom campaign simulator |
| Version Control | Git and GitHub |

## 3. Repository Structure

```text
voiz-pacer/
│
├── pacer/
│   ├── main.py
│   ├── config.py
│   ├── clock.py
│   ├── compliance.py
│   ├── dispatcher.py
│   ├── scheduler.py
│   ├── slots.py
│   ├── store.py
│   ├── retry.py
│   ├── rate_limiter.py
│   ├── logging_utils.py
│   ├── telephony.py
│   └── task_protection.py
│
├── sim/
│   ├── run_campaign.py
│   └── report.py
│
├── tests/
│
├── infra/
│   ├── main.tf
│   └── main.tf.backup
│
├── logs/
├── out/
│
├── Dockerfile
├── .dockerignore
├── .env.example
├── .gitignore
├── requirements.txt
├── INCIDENT.md
├── REPORT.md
├── AI_LOG.md
└── README.md
```

*Note: The tree describes the assessment's intended organization. Some files, such as `task_protection.py`, are subject to final integration and verification.*

## 4. Getting Started

### Prerequisites

- Python 3.11 or newer (Python 3.12 recommended).
- Git.
- Docker Desktop.
- Terraform 1.6 or newer.
- PowerShell on Windows.
- pytest.

### Clone the Repository

```bash
git clone <YOUR_REPOSITORY_URL>
cd voiz-pacer
```

### Create a Virtual Environment

**Windows PowerShell:**

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

### Install Dependencies

```powershell
pip install -r requirements.txt
```

### Run the Test Suite

```powershell
python -m pytest -q
```

### Run the Campaign Simulator

```powershell
python -m sim.run_campaign
```

The simulator reproduces a collections campaign and generates a health report containing call throughput, borrower states, retries, vendor rate-limit errors, duplicate calls, compliance violations, and other operational metrics.

## 5. Part A — Incident Diagnosis and Root Cause Analysis

### Incident Summary

The original production configuration suffered from multiple interacting failures. The campaign did not simply experience a slow telephony vendor; the underlying problems involved concurrency management, borrower state transitions, retry handling, compliance enforcement, and infrastructure configuration.

### Major Root Causes

| Incident symptom | Root cause | Impact |
|---|---|---|
| Duplicate calls | Non-atomic borrower state transitions and multiple schedulers | Multiple workers could dial the same borrower |
| Calls after Promise to Pay (PTP) | Stale borrower state and insufficient validation before dialing | Borrowers could receive unnecessary calls |
| Throughput collapse | Hung calls caused concurrency slots to remain occupied | Workers stopped making progress |
| Vendor HTTP 429 errors | Excessive call starts and uncontrolled retries | Vendor rate limits were exceeded |
| Attempts burned without calls | Attempt counters were incremented before a successful dial reservation | Borrowers exhausted their attempt limits incorrectly |
| Calls outside the permitted window | Incorrect calling-window boundary handling | Compliance risk |
| Borrower information in logs | Sensitive data was logged without adequate redaction | Personally identifiable information exposure |

### Baseline Simulator Results

The original seed-7 campaign used 8,000 borrowers, concurrency 40, two scheduler replicas, and a 2% hang rate.

| Metric | Baseline |
|---|---:|
| Dials placed | 1,966 |
| Vendor 429 responses | 852 |
| Borrowers never dialed | 7,187 |
| Stuck in progress | 40 |
| Duplicate dials within 10 minutes | 102 |
| Dials after PTP | 229 |
| Borrowers over attempt cap | 244 |
| Attempts burned without a dial | 179 |
| Log lines containing phone numbers | 4,744 |

The baseline reported zero out-of-window dials, but this was misleading: the campaign stopped at approximately 16:51 because of the slot exhaustion problem. The calling-window defect was exposed after the earlier failures were corrected.

### Misleading Incident Claims

The investigation challenged several initial assumptions:

1. **"Nothing is stuck in the database."** Incorrect. The baseline contained 40 borrowers in `in_progress`.
2. **"LLM latency caused the collapse."** A red herring. The offline simulator reproduced the throughput failure without an LLM dependency.
3. **"Increasing concurrency to 120 will fix throughput."** Incorrect. The telephony trunk had only 40 licensed channels and the vendor enforced 30 call starts per minute.
4. **"Health checks were green, so the application was healthy."** Misleading. The original health check executed `exit 0`, which did not verify application health.

### Additional Findings

- Slot release was not exception-safe.
- Queued and in-progress borrower records lacked reliable lease recovery.
- Database indexes were missing for important lookups.
- Multiple scheduler replicas could race.
- Sensitive borrower information appeared in application logs.
- The application lacked robust shutdown and readiness handling.
- ECS task and execution permissions were overly broad.
- RDS was publicly accessible and deployed in the wrong region.

## 6. Part B — Application-Level Fixes

The application was modified to address the root causes while preserving the vendor simulation and measurement harness.

### 6.1 Atomic Borrower Claims and Lease Management

**Problem:** Multiple scheduler or dispatcher instances could process the same borrower.

**Solution:**

- Introduced atomic borrower claiming.
- Added queued and in-progress lease timestamps.
- Revalidated borrower status before dialing.
- Added lease expiration and recovery.
- Prevented stale queued records from being dialed after a borrower reached a terminal state.

PostgreSQL is intended to remain the authoritative state store in production, with conditional state transitions and atomic database operations.

### 6.2 Concurrency Slot Management

**Problem:** Hung or failed calls could leak concurrency slots.

**Solution:**

- Introduced semaphore-backed `SlotPool`.
- Added an asynchronous context manager.
- Added underflow protection.
- Ensured normal exceptions and cancellation release acquired slots.
- Added timeout handling and lease recovery.

### 6.3 Rate Limiting and Retry Management

**Problem:** Multiple calls could start too quickly, generating vendor 429 responses.

**Solution:**

- Added a sliding-window rate limiter.
- Introduced retry backoff and jitter.
- Added attempt rollback for rate-limited calls.
- Prevented immediate re-enqueue loops.
- Added configurable rate-limit settings.

**Production limitation:** The current limiter is process-local. A distributed Redis-based limiter is required to enforce a global vendor or trunk limit across multiple ECS tasks.

### 6.4 Calling Window and Compliance

The application now normalizes times to Asia/Kolkata and uses a half-open calling interval:

```text
08:00:00 <= call_start < 19:00:00
```

The calling-window check is performed before dialing and after acquiring a concurrency slot.

A configurable end buffer is also available.

The current assumption is that a call must start before 19:00. Whether a call must also finish before 19:00 requires confirmation from the lender's compliance team.

### 6.5 PII Redaction

Added a logging redaction filter to prevent borrower phone numbers, names, and amounts due from appearing in application logs.

### 6.6 Service Lifecycle and Health

Improved application lifecycle handling with:

- SIGTERM and SIGINT handling.
- Health and readiness endpoints.
- Database-aware health checks.
- Graceful worker shutdown.
- Cleanup of database connections.

### 6.7 Design Decisions and Trade-offs

| Problem | Alternatives | Selected approach |
|---|---|---|
| Duplicate processing | Atomic DB claims, leader election, SQS FIFO | Atomic DB claims with leases |
| Rate limiting | Reactive retries, static quotas, sliding-window limiter | Sliding-window limiter with rollback and jitter |
| Slot leaks | Manual release, semaphore context manager, removing timeouts | Semaphore context manager and lease recovery |

Atomic database claims were selected because they remain effective across multiple application replicas. In-memory deduplication alone cannot guarantee distributed correctness.

## 7. Part B — Before and After Results

The following are recorded simulator runs, not theoretical targets.

| Metric | Baseline | Seed 7 | Seed 42 | 3 replicas | 5% hang |
|---|---:|---:|---:|---:|---:|
| Dials placed | 1,966 | 11,853 | 11,667 | 11,621 | 10,768 |
| Vendor 429s | 852 | 36 | 37 | 106 | 29 |
| Never dialed | 7,187 | 0 | 3 | 12 | 1 |
| Stuck in progress | 40 | 0 | 0 | 0 | 0 |
| Duplicate dials | 102 | 0 | 0 | 0 | 0 |
| Dials after PTP | 229 | 0 | 0 | 0 | 0 |
| Over attempt cap | 244 | 0 | 0 | 0 | 0 |
| Out-of-window dials | 0* | 1 | 0 | 0 | 1 |
| Attempts burned without dial | 179 | 0 | 0 | 0 | 0 |
| Phone numbers in logs | 4,744 | 0 | 0 | 0 | 0 |

*The baseline's zero out-of-window result was masked by the earlier throughput collapse.*

### Important Remaining Application Risks

The results show substantial improvements, but they do not demonstrate a completely resolved incident:

- Vendor 429s remain between 29 and 106 in the recorded runs.
- Two scenarios recorded one late dial.
- The process-local limiter is not a global multi-task rate limiter.
- The strict dial-start boundary still needs additional protection.

These are explicit production hardening requirements, not achieved results.

### Reproduction Commands

```powershell
python -m sim.run_campaign --seed 7 --log logs/after_s7.log --json out/after_s7.json

python -m sim.run_campaign --seed 42 --log logs/after_s42.log --json out/after_s42.json

python -m sim.run_campaign --seed 7 --replicas 3 --log logs/after_r3.log --json out/after_r3.json

python -m sim.run_campaign --seed 7 --hang-rate 0.05 --log logs/after_h05.log --json out/after_h05.json
```

## 8. Part C — Cloud and Infrastructure Hardening

### Original Infrastructure Problems

The original AWS configuration amplified the application failures.

| Original configuration | Problem |
|---|---|
| SQS visibility timeout: 60 seconds | Messages could become visible while a call was still running |
| No Dead Letter Queue | Repeatedly failing messages lacked controlled isolation |
| `MAX_CONCURRENCY=40` per task | Two tasks could create 80 local dialers against a 40-channel trunk |
| CPU-based autoscaling | More ECS tasks multiplied local workers and schedulers |
| `stopTimeout=30` | Tasks could be killed while calls were still active |
| `exit 0` health check | Application failures remained undetected |
| Public RDS and unrestricted port 5432 | Database exposure |
| Region `us-east-1` | Did not meet the proposed India-region deployment requirement |
| Hardcoded credentials | Secret exposure risk |
| Wildcard IAM permissions | Excessive access |
| No CloudWatch retention | Unbounded log retention and storage costs |

### Infrastructure Changes

The hardened Terraform configuration includes:

- AWS region `ap-south-1`.
- Private RDS deployment.
- Database ingress restricted to the ECS task security group.
- KMS encryption.
- AWS Secrets Manager integration.
- Separate ECS execution and task IAM roles.
- SQS visibility timeout of 720 seconds.
- SQS Dead Letter Queue with a maximum receive count of 3.
- RDS Multi-AZ, automated backups, deletion protection, and enforced SSL.
- CloudWatch log retention of 30 days.
- ECS Fargate tasks in private subnets.
- Fixed desired task count of two.
- Deployment circuit breaker.
- Container Insights.
- Read-only container root filesystem.

### Docker Hardening

The Dockerfile uses:

- `python:3.12-slim`.
- A non-root application user.
- Dependency installation from `requirements.txt`.
- Explicit copying of application code.
- Docker health checks.
- A `.dockerignore` that excludes secrets, infrastructure files, tests, logs, and generated artifacts.

The `.env` file is excluded from Docker build context and Git tracking. Real credentials must never be committed.

### Safe Shutdown Design

Calls may last up to 600 seconds, while ECS Fargate supports a maximum `stopTimeout` of 120 seconds.

Therefore, increasing `stopTimeout` alone cannot guarantee that an active call survives task termination.

The intended defense-in-depth strategy is:

1. Enable ECS Task Scale-In Protection while calls are active.
2. Stop accepting new work when SIGTERM arrives.
3. Mark the task unready.
4. Stop scheduler activity and queue polling.
5. Release unstarted messages.
6. Allow in-flight calls to finish.
7. Close database connections after draining.
8. Use borrower leases and SQS visibility timeouts as crash-recovery mechanisms.

Task-protection lifecycle and end-to-end shutdown behavior require final verification before production readiness can be claimed.

### Infrastructure Validation

The following checks have been performed:

| Validation | Result |
|---|---|
| Terraform formatting | Passed |
| Terraform initialization | Passed |
| Terraform validation | Passed |
| Docker image build | Passed |
| Non-root Docker user verification | Passed |
| Python test suite | 14 passed |
| Checkov / tfsec | Pending |
| Hadolint | Pending |
| Full shutdown and task-protection verification | Pending |

**No AWS deployment is performed as part of this assessment.**

## 9. Part C — Scaling and Capacity Analysis

The telephony provider imposes two external constraints:

- 40 licensed concurrent SIP channels.
- 30 call starts per minute.

Using the simulator's approximate mean call holding time:

```text
W = 123.2 seconds
```

Little's Law:

```text
L = λ × W
```

At 40 concurrent channels:

```text
λ = 40 / 123.2

λ ≈ 0.325 calls/second

λ ≈ 19.5 calls/minute

λ ≈ 1,170 calls/hour
```

The vendor's 30-starts-per-minute allowance would require approximately:

```text
30 × 123.2 / 60 ≈ 61.6 concurrent channels
```

However, the existing trunk only provides 40 channels.

### Scaling Decision

For the single-lender, single-trunk deployment:

- Avoid CPU-based autoscaling.
- Maintain two static ECS tasks across availability zones.
- Configure 20 concurrent calls per task.
- Enforce a shared global channel limit when distributed coordination is introduced.

For a multi-lender deployment, horizontal scaling should be governed by licensed channel capacity and shared rate-limit budgets rather than CPU alone.

### Concurrency Sweep

The planned test values are:

```text
20, 40, 60, 80, 120
```

Expected capacity behavior from the assessment model:

| Concurrency | Expected throughput |
|---:|---:|
| 20 | ~580 dials/hour |
| 40 | ~1,150 dials/hour |
| 60–62 | ~1,750 dials/hour |
| 80 | Rate-limited plateau |
| 120 | Rate-limited plateau |

These are guide-derived expected values. Actual measured sweep results should be recorded separately before treating them as verified performance results.

## 10. Part C — CloudWatch Alerting

The following five logical alarms are proposed:

| Alarm | Metric and threshold | Detection objective |
|---|---|---|
| Vendor429Storm | Vendor429Count greater than 10 for two 1-minute periods | Detect rate-limit storms |
| ThroughputCollapse | DialsPlacedCount below 50 for five 1-minute periods during calling hours | Detect throughput degradation |
| SlotSaturationAndTimeouts | More than 10 dial timeouts in five minutes, or zero free slots with no completed dials | Detect slot exhaustion |
| RBIComplianceWindowBreach | OutOfWindowDialAttempt greater than zero in one minute | Detect any out-of-window dial |
| SQSDLQNonEmpty / OldestMessageAge | DLQ messages above zero or oldest message age above 300 seconds | Detect poison messages and queue backlog |

The current Terraform configuration directly defines three alarm resources. The remaining logical alarms need to be implemented and validated before claiming full five-alarm coverage.

## 11. Part C — Monthly AWS Cost Estimate

The assessment uses an illustrative exchange-rate assumption of USD 1 = ₹84.

### One Lender — Approximately 12,500 Dials/Day

| Component | Monthly estimate |
|---|---:|
| ECS Fargate | $38 |
| RDS PostgreSQL Multi-AZ | $56 |
| SQS | $1 |
| Networking | $40 |
| CloudWatch | $5 |
| KMS and Secrets Manager | $2 |
| **Total** | **~$142 / ₹11,900** |

### Fifty Lenders — Approximately 500,000 Dials/Day

| Component | Monthly estimate |
|---|---:|
| ECS Fargate | $360 |
| RDS PostgreSQL | $790 |
| ElastiCache Redis | $306 |
| SQS | $24 |
| Networking | $155 |
| CloudWatch | $30 |
| KMS and Secrets Manager | $24 |
| **Total** | **~$1,689 / ₹1.42 lakh** |

These are planning estimates, not live AWS quotations. Carrier minutes, SIP trunk charges, and voice/LLM inference costs are excluded.

## 12. Part D — Future Architecture: 50 Lenders and 500,000 Dials/Day

The current implementation is a starting point. Supporting 50 lenders requires distributed coordination, stronger tenant isolation, and asynchronous call lifecycle management.

### What Breaks at Scale

1. Local concurrency and rate limiters cannot enforce global trunk limits across multiple tasks.
2. A single shared queue can cause one lender to starve another.
3. Unpartitioned database polling increases contention and query costs.
4. Long-running call coroutines make task deployments and scale-in difficult.
5. A single telephony vendor becomes a single point of failure.
6. Global compliance settings cannot represent different lender policies.
7. Missing CDR reconciliation can hide lost events and billing discrepancies.

### Target Architecture

```mermaid
flowchart TD
    A[Campaign Upload / API] --> B[Policy-Aware Scheduler]
    B --> C[(PostgreSQL / Aurora)]
    B --> D[SQS Fair Queues]
    D --> E[Dispatcher Workers on ECS]
    E <--> F[(Redis Global Rate Limiter)]
    E --> G[Multi-Vendor SIP Router]
    G --> H[Vendor A]
    G --> I[Vendor B]
    H --> J[Webhook / CDR Ingestor]
    I --> J
    J --> C
    J --> F
    C --> K[Compliance and Audit]
```

### Target AWS Architecture

**Primary region:** `ap-south-1` (Mumbai)  
**Disaster recovery region:** `ap-south-2` (Hyderabad)

Proposed services:

- ECS Fargate for schedulers, dispatchers, and webhook ingestion.
- Amazon Aurora PostgreSQL or RDS PostgreSQL for durable borrower and campaign state.
- RDS Proxy for database connection pooling.
- ElastiCache Redis for distributed rate limiting and channel leases.
- Amazon SQS for distributed dispatch queues and DLQs.
- AWS KMS and Secrets Manager for encryption and secret management.
- Amazon S3 Object Lock for compliance and CDR archives.
- CloudWatch and OpenTelemetry for observability.

### Distributed State and Rate Limiting

PostgreSQL remains the authoritative source for borrower state and call attempts.

Redis provides shared, short-lived coordination for:

- Per-trunk channel leases.
- Vendor rolling-window rate limits.
- Circuit-breaker state.
- Cached compliance information.

Atomic Redis Lua operations can reserve channel capacity and call-start permits together.

### Borrower State Machine

```text
pending
   |
   v
queued
   |
   v
dialing
   |
   v
in_call
   |
   +------> retry_wait
   |
   +------> done
   |
   +------> dnd_blocked
   |
   +------> window_deferred
```

Each call should carry an idempotency key, borrower identifier, lender identifier, attempt number, lease owner, lease expiry, and version number.

### Multi-Tenant Fairness

Use per-lender logical queues and Weighted Fair Queuing or Deficit Round Robin.

This prevents a large campaign from monopolizing all dispatch capacity and allows each lender to receive its contracted capacity.

PostgreSQL Row-Level Security (RLS) should enforce lender isolation. Per-lender S3 prefixes and encryption keys provide additional isolation for audit records and exports.

### Capacity for 500,000 Dials/Day

Inside an 11-hour calling window:

```text
500,000 / 39,600 seconds

≈ 12.63 dials/second

≈ 758 dials/minute

≈ 45,455 dials/hour
```

With mean holding time of approximately 123.2 seconds:

```text
12.63 × 123.2 ≈ 1,556 concurrent channels
```

Allowing for peak traffic and retry skew, the proposed target is approximately 2,300–2,500 licensed channels across multiple trunks and vendors.

### What Actually Delivers 2× Throughput?

Increasing ECS task count alone does not increase telephony capacity.

The current 40-channel trunk supports approximately 1,170 dials/hour. Doubling only the channel count would still encounter the 30-starts-per-minute vendor limit.

A 2× throughput target of approximately 2,340 dials/hour requires both:

- Approximately 85–90 licensed channels.
- At least 45 permitted call starts per minute.

A further software improvement is to separate INVITE setup timeout from maximum conversation duration. Failing silent INVITEs after approximately 60 seconds instead of holding a channel for the full 600-second timeout reduces wasted channel occupancy.

### Roadmap

| Timeline | Deliverables |
|---|---|
| Next 2 weeks | Safely relaunch Lender A, complete task-protection and drain testing, implement global Redis rate limiting, complete compliance boundary verification, add five CloudWatch alarms, and automate CDR reconciliation |
| Next quarter | Multi-vendor routing, per-lender fair queues, configurable compliance policies, PostgreSQL RLS and partitioning, RDS Proxy, asynchronous call lifecycle, and India-based disaster recovery |

### Open Questions

The following require confirmation from business, operations, or compliance teams:

1. Must calls finish before 19:00, or only start before 19:00?
2. Do carrier failures count toward the daily contact-attempt cap?
3. Should scheduled borrower callbacks override standard retry intervals?
4. What are the exact retention periods for operational logs and CDR audit records?
5. Should borrowers shared between lenders have cross-lender cooling-off rules?
6. How should borrowers affected by duplicate calls or incorrectly burned attempts be handled before relaunch?
7. Is PostgreSQL RLS sufficient for every lender, or do some banks require dedicated database infrastructure?

## 13. Testing and Verification Summary

The following verification has been recorded during development:

```powershell
python -m py_compile .\pacer\dispatcher.py

python -m pytest -q

terraform -chdir=infra fmt -check

terraform -chdir=infra validate

docker build -t voiz-pacer:local .
```

Latest recorded Python test result:

```text
14 passed
```

The Terraform configuration has passed formatting and validation, and the Docker image has built successfully.

Additional security scans, the concurrency sweep, five-alarm completion, and final shutdown lifecycle verification remain outstanding.

## 14. Security and Deployment Notes

- Never commit `.env` or real API keys.
- Use `.env.example` for local configuration documentation.
- Keep credentials in AWS Secrets Manager.
- Do not deploy the assessment infrastructure to AWS.
- Do not change the vendor implementation or simulator measurement harness.
- Treat all synthetic borrower data as sensitive.
- Validate infrastructure changes before any production deployment.

## 15. Assessment Deliverables

The repository should contain:

| Deliverable | Purpose |
|---|---|
| `README.md` | Project overview, setup, architecture, and assessment summary |
| `REPORT.md` | Consolidated RCA, implementation decisions, evidence, infrastructure analysis, and future design |
| `AI_LOG.md` | AI tools, important prompts, and documented AI limitations |
| `pacer/` | Application fixes |
| `tests/` | Regression tests |
| `infra/main.tf` | Hardened infrastructure configuration |
| `Dockerfile` | Hardened container build |
| `.dockerignore` | Build-context exclusions |
| `.env.example` | Safe local configuration template |
| `out/` | Simulator JSON evidence |
| `logs/` | Relevant simulator logs, with sensitive data excluded |

---

## Conclusion

INC-2411 was a compound application and infrastructure failure rather than a single vendor-performance issue.

The investigation identified failures in borrower claiming, concurrency-slot management, rate limiting, retries, compliance enforcement, logging, infrastructure security, and task lifecycle management.

The application changes significantly improved the recorded simulator results, including duplicate-call prevention, borrower-state recovery, and PII redaction. However, residual vendor 429 responses and occasional late dial starts remain explicit issues requiring further engineering work.

The proposed cloud and distributed architecture provides a path toward a multi-tenant platform capable of supporting 50 lenders and approximately 500,000 dials per day while maintaining controlled concurrency, compliance, fairness, observability, and resilience.

**The guiding principle: scale the system according to real telephony capacity and enforce correctness through shared state, not by simply adding more workers.**
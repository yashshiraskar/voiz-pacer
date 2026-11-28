# VOIZ Pacer Platform Engineering Assessment

**Incident INC-2411 \| Lender A \| 24 November 2026**\
**Scope:** Parts A--D \| **Evidence status:** simulator runs and local
validation; no AWS deployment performed

## 1. Executive Summary & Root-Cause Analysis --- Part A

INC-2411 was a compound application and infrastructure failure: hung
telephony calls leaked all 40 dispatcher slots, non-atomic scheduling
allowed duplicate and post-PTP calls, vendor throttling consumed
attempts without dialing, and compliance/logging controls were
insufficient. The strongest verified post-fix simulator run placed
11,853 dials versus 1,966 at baseline (6.03×), while eliminating stuck
borrowers, duplicate calls, post-PTP calls, attempt-cap violations,
burned attempts and PII-bearing log lines in that run. **The result is
not yet a zero-breach acceptance:** one post-fix scenario recorded a
late dial, and vendor 429s remained; no production AWS deployment or
live carrier test was performed.

### Incident symptom → root cause → code reference → evidence

  ------------------------------------------------------------------------------------------------------------
  Symptom          Root cause             Primary reference                                  Verified baseline
                                                                                                      evidence
  ---------------- ---------------------- ---------------------------------------------- ---------------------
  Throughput       Uncaught               `pacer/dispatcher.py:31–58`; `pacer/slots.py`  40 stuck in-progress;
  collapse;        `TimeoutError` escaped                                                          1,966 dials
  restart          the call path without                                                 
  temporarily      releasing the slot or                                                 
  recovered        restoring borrower                                                    
  capacity         state. Forty leaked                                                   
                   slots exhausted the                                                   
                   dispatcher.                                                           

  Duplicate calls, Scheduler/dispatcher   `pacer/store.py:77–90`; `scheduler.py:34–43`;    102 duplicates; 229
  post-PTP calls   used non-atomic        `dispatcher.py:27–35`; original                  post-PTP dials; 244
  and attempt-cap  check-then-act state   `infra/main.tf:25`                                borrowers over cap
  breaches         handling; SQS                                                         
                   visibility was shorter                                                
                   than a long call,                                                     
                   permitting redelivery                                                 
                   while work was active.                                                

  Calls after      Inclusive hour         `pacer/compliance.py:7–9`; `dispatcher.py`          Baseline: 0 late
  19:00            comparison admitted                                                      dials, latest dial
                   the 19:00 hour;                                                                16:51:30 IST
                   dispatch did not                                                      
                   enforce the exact                                                     
                   dial-start boundary.                                                  
                   Baseline seed 7's zero                                                
                   late dials was                                                        
                   misleading because                                                    
                   slot exhaustion                                                       
                   stopped activity at                                                   
                   16:51.                                                                

  Three attempts   Attempt count advanced `dispatcher.py:33,44–49`                         179 attempts burned
  burned with zero before vendor                                                           without a dial; 852
  or one ring      acceptance; 429s were                                                           vendor 429s
                   not refunded and no                                                   
                   proactive client-side                                                 
                   rate limiter                                                          
                   constrained starts.                                                   

  Borrower PII in  Dispatcher logged      `dispatcher.py:37–38,55,61`;                     4,744 phone-bearing
  application logs borrower-identifying   `logging_utils.py:5–14`                                    log lines
                   fields; logging had no                                                
                   adequate redaction                                                    
                   filter.                                                               

  ECS scale-in     Short stop timeout, no Original `infra/main.tf:116,124–128,154–177`;    Infrastructure/code
  dropped calls;   reliable drain         `pacer/main.py`                                  inspection; no live
  health checks    lifecycle and a health                                                       ECS chaos test
  stayed green     check that always                                                     
                   returned success did                                                  
                   not represent                                                         
                   application readiness.                                                

  Public database, RDS was public in      Original                                               Configuration
  wrong region,    `us-east-1`, database  `infra/main.tf:15,34–39,57–58,68–70,120–121`              inspection
  hardcoded        ingress was exposed,                                                  
  secrets and      secrets were embedded                                                 
  unbounded logs   in Terraform, and                                                     
                   CloudWatch retention                                                  
                   was not bounded.                                                      
  ------------------------------------------------------------------------------------------------------------

### Baseline profile

  Metric                                                        Baseline
  ------------------------------------------------- --------------------
  Borrowers / dials placed                                 8,000 / 1,966
  Vendor 429s / reached RPC / PTP                        852 / 530 / 213
  Never dialed / stuck in progress                            7,187 / 40
  Duplicate dials / dials after PTP                            102 / 229
  Over attempt cap / attempts burned without dial              244 / 179
  Phone-bearing log lines                                          4,744
  Latest dial / out-of-window dials                   16:51:30 IST / 0\*

`*` Zero late dials is not proof of compliance: the baseline stopped
placing calls well before the calling-window boundary because all 40
slots were stuck.

### Debunked or misleading claims

  -----------------------------------------------------------------------
  Claim                               Finding
  ----------------------------------- -----------------------------------
  "Nothing is stuck in the DB."       False: baseline had 40
                                      `in_progress` borrowers.

  GLM/Langfuse p95 caused the         A red herring for this simulator
  collapse.                           incident; the reproducible failure
                                      was in telephony timeout/slot
                                      lifecycle.

  "Increase `max_concurrency` to      Unsafe as a standalone fix: local
  120."                               workers cannot create licensed SIP
                                      channels or increase the vendor
                                      start-rate quota; more workers can
                                      amplify 429s.

  "Health checks are green, so the    False assurance: an unconditional
  service is healthy."                success check does not test DB
                                      readiness, worker progress, free
                                      slots or dial throughput.
  -----------------------------------------------------------------------

### Additional findings

-   `SlotPool` release/underflow and task-lifecycle behavior required
    stronger ownership guarantees.
-   Missing/insufficient indexes and lack of crash-recovery leases could
    amplify polling and strand work after process death.
-   Wildcard IAM, public ECS networking, mutable/unpinned container
    inputs and `.env` in the build context increased blast radius.
-   The original test set did not adequately exercise timeout cleanup,
    multi-replica claims, exact compliance boundaries, 429 attempt
    rollback or PII redaction.

## 2. Code Fixes, Multi-Pod Trade-Offs & Verification --- Part B

### Implemented application changes

The `pacer/` changes add atomic state claims and lease recovery, a
semaphore-backed slot pool with context-managed release, a
sliding-window rate limiter, 429 rollback/backoff, exact IST
calling-window checks, dispatch-time compliance validation, PII
redaction, and improved health/shutdown handling. Regression coverage
increased to 14 passing tests (`python -m pytest -q`: **14 passed**).
`pacer/telephony.py` and `sim/report.py` were not intentionally
modified; final repository verification must still confirm this with
`git diff 3596ae2d -- pacer/telephony.py sim/report.py`.

### Multi-pod design choices

  -----------------------------------------------------------------------------
  Problem                 Alternatives and        Selected approach
                          trade-offs              
  ----------------------- ----------------------- -----------------------------
  Duplicate scheduling    Leader election reduces Atomic PostgreSQL claim
                          concurrent schedulers   (`FOR UPDATE SKIP LOCKED`),
                          but is a single         conditional state transition
                          coordination point and  and expiring lease; reaper
                          does not prevent        recovers expired work. This
                          redelivery.             is the durable multi-pod
                          FIFO/in-memory dedup is correctness boundary.
                          bounded or pod-local    
                          and cannot replace      
                          durable state checks.   

  429 storm / burned      Reactive backoff alone  Proactive sliding-window
  attempts                reacts after quota is   limiter plus attempt rollback
                          exceeded. Static `30/N` and jittered retry. The
                          pod allocation is       current in-process limiter is
                          brittle as task count   not a global multi-pod quota;
                          changes.                production requires Redis Lua
                                                  reservations keyed by
                                                  trunk/vendor.

  Slot leaks on hung      Manual `release()` in   `asyncio.Semaphore` with
  calls                   each exception branch   `async with`, explicit
                          is easy to omit;        timeout/cancellation cleanup
                          removing timeouts lets  and a DB lease reaper for
                          hung calls hold         process death.
                          capacity indefinitely.  
  -----------------------------------------------------------------------------

### Compliance decision

The simulator/reporting convention used here is a hard dial-start
interval of **\[08:00:00, 19:00:00) IST**: a call may start before
19:00, but no new call may start at or after 19:00.
`window_end_buffer_s` remains configurable. A 30-second operational
guard can reduce scheduler/jitter risk, but it is not a substitute for
checking the actual dispatch timestamp. Lender A Compliance must decide
whether a call started at 18:58 and ending at 19:04 is compliant; if
call completion must precede 19:00, a larger buffer (for example, 600
seconds) is required.

### Simulator verification

The baseline and four post-fix scenarios below are the recorded values
in the existing Part A/B report artifacts. The post-fix seed-7 and
5%-hang runs each had one late dial; seed 42 and three-replica runs
recorded zero.

  Metric                           Baseline   Seed 7   Seed 42   3 replicas   5% hang
  ------------------------------ ---------- -------- --------- ------------ ---------
  Dials placed                        1,966   11,853    11,667       11,621    10,768
  Vendor 429s                           852       36        37          106        29
  Never dialed                        7,187        0         3           12         1
  Stuck in progress                      40        0         0            0         0
  Duplicate dials                       102        0         0            0         0
  Dials after PTP                       229        0         0            0         0
  Over attempt cap                      244        0         0            0         0
  Out-of-window dials                   0\*        1         0            0         1
  Attempts burned without dial          179        0         0            0         0
  Phone-bearing log lines             4,744        0         0            0         0

`*` Baseline zero is masked by early slot exhaustion. Post-fix dials
increased by approximately 5.5×--6.0× across these scenarios; the best
run was 6.03× baseline. The 3-replica scenario's 106 vendor 429s show
that a process-local limiter is insufficient for production-wide quota
enforcement.

### Regression result and release gaps

-   Current test suite: **14 passed**. The earlier Part B report records
    that the 8 regression tests fail on original commit `3596ae2d`;
    rerun that historical comparison if it must be independently
    demonstrated in the final review.
-   Remaining Part B release gaps: eliminate residual late starts with
    an atomic dispatch-time guard/safety buffer; replace local rate
    limiting with shared Redis quota reservations; rerun multi-pod
    tests.

## 3. Cloud & Infrastructure Hardening --- Part C

### How infrastructure amplified INC-2411

-   **SQS visibility 60s vs calls up to 600s:** a message could become
    visible while its call was still active, allowing redelivery.
-   **`stopTimeout=30` and no reliable drain:** scale-in/deployment
    could terminate a task while calls remained active.
-   **Health check `exit 0`:** ECS could treat an unhealthy or
    non-progressing process as healthy.
-   **Per-task concurrency 40 with 2--6 tasks:** local capacity could
    multiply to 80--240 dialers while the trunk remained limited to 40
    licensed channels and the vendor quota remained 30 starts/min,
    creating a 429 feedback loop.

### Prioritized hardening

  -----------------------------------------------------------------------
  Priority                Change                  Rationale / evidence
  ----------------------- ----------------------- -----------------------
  P0                      Region `ap-south-1`;    Prevent data exposure,
                          private DB; ingress     duplicate redelivery,
                          restricted to ECS task  quota multiplication
                          security group; secrets and avoidable call
                          removed from Terraform  loss.
                          and image;              
                          least-privilege IAM;    
                          SQS visibility 720s +   
                          DLQ; fixed two tasks    
                          and 20                  
                          concurrency/task; real  
                          health endpoint; task   
                          drain/protection        

  P1                      KMS encryption,         Improve recovery,
                          Multi-AZ, 14-day        network isolation,
                          backups, deletion       auditability and
                          protection/final        container security.
                          snapshot, forced SSL,   
                          private subnets/no      
                          public IP, 30-day       
                          CloudWatch retention,   
                          hardened non-root image 

  P2                      VPC endpoints, remote   Improve operational
                          encrypted S3 Terraform  resilience and
                          state with locking,     multi-pod coordination.
                          Redis global            
                          channel/rate governor,  
                          deployment circuit      
                          breaker, Container      
                          Insights and complete   
                          alarms                  
  -----------------------------------------------------------------------

Local validation completed: `terraform fmt -check`, `terraform init`,
and `terraform validate` succeeded; `docker build -t voiz-pacer:local .`
succeeded; image inspection confirmed the configured user is `pacer`
(non-root). No AWS deployment was performed. `.dockerignore` excludes
`.env`, VCS data, tests, simulator outputs and documentation from the
build context; `.env.example` provides placeholders rather than
credentials.

### Safe shutdown for calls lasting up to ten minutes

AWS Fargate's `stopTimeout` ceiling is **120 seconds**, shorter than the
600-second maximum call. Raising `stopTimeout` cannot solve the full
lifecycle. The intended design combines ECS Task Scale-In Protection
through `$ECS_AGENT_URI/task-protection/v1/state`, a `SIGTERM` drain
that stops new work and waits for active calls, and **720-second SQS
visibility / DB leases** so messages are not redelivered while work is
legitimately active. The task-protection monitor must refresh its
15-minute expiry while active and disable protection only after the
drain is complete. The Python module was edited and the test suite
passed, but full `main.py`/dispatcher drain integration and live ECS
scale-in testing remain unverified; do not describe this as
production-proven.

### Capacity and measured concurrency sweep

Little's Law with mean holding time **W ≈ 123.2s** gives 40 channels /
123.2s ≈ 0.325 starts/s ≈ **19.5 starts/min or 1,170 dials/hour**. A 30
starts/min vendor ceiling requires about 62 channels; therefore the
40-channel trunk is the first constraint. For one trunk, use two fixed
HA tasks with 20 concurrency each rather than CPU-only autoscaling,
which can multiply dialers without increasing licensed capacity.

The locally observed sweep used concurrency **40, 65, 80 and 120** (seed
7); it did not include the requested 20 and 60 runs. Results:

  ---------------------------------------------------------------------------
     Concurrency   Dials placed    Vendor 429s   Never dialed   Out-of-window
  -------------- -------------- -------------- -------------- ---------------
              40         11,351             98              8               0

              65         15,466            908              2               1

              80         15,677          1,094              1               0

             120         15,440          1,036              2               5
  ---------------------------------------------------------------------------

Concurrency 80 produced the highest dial count in this measured set, but
only 1.4% more than 65 while 429s rose to 1,094. At 120, dials fell
slightly and five late dials occurred. This is evidence against treating
concurrency as a direct throughput control; the sweep is not a
production capacity benchmark. Run the missing 20 and 60 points before
claiming the requested five-point sweep is complete.

### Five logical CloudWatch alarms

  -------------------------------------------------------------------------------------
  Alarm             Metric / threshold              Detection target  Implementation
                                                                      status
  ----------------- ------------------------------- ----------------- -----------------
  Vendor 429 storm  `VOIZ/Pacer:Vendor429Count`     \~2 min           Terraform
                    \>10 for 2 × 60s periods                          resource present;
                                                                      metric publishing
                                                                      must be
                                                                      confirmed.

  Throughput        `VOIZ/Pacer:DialsPlacedCount`   \~5 min           Metric
  collapse          \<50 over 5 min during                            instrumentation
                    operating window                                  and alarm still
                                                                      required.

  Slot saturation / `DialTimeoutCount` \>10, or     \~5 min           Metric
  timeouts          `FreeSlots=0` with no completed                   instrumentation
                    dials for 5 min                                   and alarm still
                                                                      required.

  RBI compliance    `OutOfWindowDialAttempt` \>0 in \~1 min           Terraform
  breach            60s                                               resource present;
                                                                      metric publishing
                                                                      must be
                                                                      confirmed.

  DLQ / queue delay SQS DLQ visible messages \>0;   \~1--5 min        DLQ
                    oldest message age \>300s                         visible-message
                                                                      alarm present;
                                                                      oldest-age alarm
                                                                      still required.
  -------------------------------------------------------------------------------------

The current Python tree search did not find a custom CloudWatch
`put_metric_data` publisher. Therefore, custom-metric alarms must not be
represented as operational until a publisher or agent is configured and
the metrics are observed in CloudWatch. Terraform currently contains
three alarm resources: vendor 429, DLQ visible messages and
out-of-window attempts.

### Monthly AWS planning estimate

The Part C guide's planning estimate is approximately **\$142/month
(\~₹11,900) for one lender** and **\$1,689/month (\~₹1.42 lakh) for 50
lenders / 500,000 dials per day**. These are architecture-level
estimates, not a live AWS Pricing Calculator quote; actual cost depends
on region/AZ hours, RDS sizing and storage, NAT or VPC endpoint traffic,
logs, SQS, Redis and data transfer. SIP carrier minutes and voice/LLM
inference are excluded. Reprice with current `ap-south-1` rates and the
final resource sizes before approval.

## 4. Way Forward: 50 Lenders & 5 Lakh Dials/Day --- Part D

### Scale limits, in priority order

1.  Process-local `SlotPool` and rate limiter cannot coordinate shared
    trunk channels/CPS across pods.
2.  One FIFO queue permits a large lender campaign to starve another
    lender's urgent callbacks.
3.  One unpartitioned database without RLS/connection pooling risks
    contention and cross-tenant data exposure.
4.  Coupling a worker to a 10-minute call makes deploys and scale-in
    disruptive.
5.  One telephony vendor is a platform-wide single point of failure.
6.  Global hardcoded compliance rules cannot represent lender-specific
    windows, DND, holidays and attempt caps.
7.  Missing CDR reconciliation leaves webhook loss, billing differences
    and compliance drift undetected.

### Target Pacer design

``` mermaid
flowchart LR
  DB[(PostgreSQL: RLS, partitions)] --> SCH["Policy scheduler\nSKIP LOCKED + leases"]
  SCH --> Q["Per-lender / tier queues"]
  Q --> W["Fair dispatcher\nWFQ / DRR"]
  W <--> R["Redis Lua\nchannel leases + CPS/CPM"]
  W --> V["Health-aware SIP router\ncircuit breakers"]
  V --> A["Vendor A"]
  V --> B["Vendor B"]
  A --> H["Webhook + CDR reconciler"]
  B --> H
  H --> DB
  H --> R
```

Borrower lifecycle:
`pending → queued → dialing → in_call → retry_wait | done | dnd_blocked | window_deferred`.
Use idempotency keys and expiring leases; enforce fail-closed compliance
at schedule and dial time. Redis Lua atomically reserves both trunk
capacity and rolling start-rate tokens. Vendor health scoring and
circuit breakers shift traffic away from unhealthy carriers. WFQ/DRR
protects each lender's contracted floor while allowing unused capacity
to be borrowed.

### Target AWS architecture and India residency

``` mermaid
flowchart TB
  subgraph IN["India primary: ap-south-1 (Mumbai), Multi-AZ"]
    ECS["ECS Fargate\nscheduler / dispatcher / webhook"]
    SQS["SQS sharded queues + DLQs"]
    REDIS["ElastiCache Redis Multi-AZ"]
    PROXY["RDS Proxy"]
    DB[("Aurora / RDS PostgreSQL\nMulti-AZ + RLS + partitions")]
    S3["S3 compliance archive\nObject Lock + KMS"]
    CW["CloudWatch + OpenTelemetry"]
    ECS --> SQS
    ECS --> REDIS
    ECS --> PROXY --> DB
    ECS --> CW
    ECS --> S3
  end
  subgraph DR["India DR: ap-south-2 (Hyderabad)"]
    DRDB[("Aurora Global DB secondary")]
    DRS3["S3 cross-region replica"]
    DRECS["Warm-standby ECS"]
  end
  DB --> DRDB
  S3 --> DRS3
```

Use PostgreSQL RLS keyed by `lender_id`, per-lender S3 prefixes/KMS
keys, private subnets and no PII in logs. The proposed DR objectives in
the design are RPO \<5 minutes and RTO \<30 minutes; these require a
tested failover design and are targets, not measured guarantees.

### Ops' 2× throughput request

At 40 channels and W≈123.2s, capacity is \~1,170 dials/hour. Doubling
channels to 80 alone hits the 30 starts/min vendor ceiling
(\~1,800/hour), only **1.54×** baseline. A 2× target (\~2,340/hour, \~39
starts/min) therefore requires both **at least 85--90 licensed channels
and at least 45 starts/min** (or an additional trunk/vendor). Separating
a 60-second INVITE setup timeout from a 600-second conversation timeout
reduces time lost to silent INVITEs; the design guide estimates a \~9.5%
software throughput improvement, subject to validation against carrier
behavior.

### Roadmap and alerting

-   **Next 2 weeks:** finish drain/scale-in chaos test; shared quota and
    channel governor; exact dispatch-time compliance guard; publish and
    verify all five alarms; daily vendor CDR-to-database reconciliation;
    deploy hardened Lender A stack only after compliance sign-off.
-   **Next quarter:** Redis multi-AZ coordination, sharded fair queues,
    asynchronous webhook/CDR lifecycle, multi-vendor routing, lender
    policy engine, PostgreSQL RLS/partitioning/RDS Proxy, and Hyderabad
    DR game day.
-   **10-minute detection:** 429 storm (\~2 min), throughput collapse
    (\~5 min), timeout/slot saturation (\~5 min), out-of-window attempt
    (\~1 min), DLQ/oldest-message age (\~1--5 min).

### Business and compliance decisions required

Confirm: (1) whether an 18:58 start ending at 19:04 is compliant; (2)
whether 503/INVITE timeout attempts count toward daily caps; (3)
callback-slot SLA versus linear retry backoff; (4) CDR retention versus
DPDP and lender audit requirements; (5) cross-lender borrower
overlap/cooling-off policy; (6) remediation and suppression for
borrowers affected on 24 November; and (7) whether Tier-1 lenders
require dedicated databases rather than RLS plus per-lender keys.

------------------------------------------------------------------------

**Acceptance statement:** Application regression tests pass and local
Terraform/Docker validation succeeded. Simulator results show a
substantial throughput recovery and strong improvement in
borrower-state/PII invariants, but late-start and 429 residuals remain
in some scenarios; the five-point concurrency sweep, full alarm
instrumentation, complete graceful-drain integration and live AWS
verification are still outstanding. No production deployment is claimed.

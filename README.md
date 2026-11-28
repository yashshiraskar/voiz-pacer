from docx import Document
from docx.shared import Inches, Pt, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.section import WD_SECTION
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from pathlib import Path

out = Path("/mnt/data")
doc = Document()
sec = doc.sections[0]
sec.top_margin = Inches(0.55)
sec.bottom_margin = Inches(0.55)
sec.left_margin = Inches(0.65)
sec.right_margin = Inches(0.65)
sec.header_distance = Inches(0.25)
sec.footer_distance = Inches(0.25)

styles = doc.styles
styles["Normal"].font.name = "Aptos"
styles["Normal"].font.size = Pt(8.5)
styles["Normal"].paragraph_format.space_after = Pt(3)
styles["Normal"].paragraph_format.line_spacing = 1.0
for s, size in [("Title", 19), ("Heading 1", 13), ("Heading 2", 10)]:
    styles[s].font.name = "Aptos Display"
    styles[s].font.size = Pt(size)
    styles[s].font.bold = True
    styles[s].font.color.rgb = RGBColor(31, 78, 121)

# header/footer
header = sec.header.paragraphs[0]
header.text = "VOIZ PACER INCIDENT  |  PART A + PART B"
header.style = "Caption"
footer = sec.footer.paragraphs[0]
footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
footer.add_run("INC-2411  •  Engineering assessment report  •  28 Nov 2026")
 
def title(t, subtitle=None):
    p=doc.add_paragraph()
    p.style="Title"
    p.add_run(t)
    if subtitle:
        q=doc.add_paragraph()
        q.alignment=WD_ALIGN_PARAGRAPH.LEFT
        r=q.add_run(subtitle); r.italic=True; r.font.size=Pt(9)
def h(t, level=1): doc.add_heading(t, level=level)
def para(t, boldlead=None):
    p=doc.add_paragraph()
    if boldlead and t.startswith(boldlead):
        p.add_run(boldlead).bold=True; p.add_run(t[len(boldlead):])
    else: p.add_run(t)
    return p
def bullets(items):
    for x in items:
        p=doc.add_paragraph(style="List Bullet")
        p.paragraph_format.space_after=Pt(1)
        p.add_run(x)
def table(headers, rows, widths=None, font=7.4):
    t=doc.add_table(rows=1, cols=len(headers))
    t.style="Light Shading Accent 1"
    for i,x in enumerate(headers):
        t.rows[0].cells[i].text=x
    for row in rows:
        cells=t.add_row().cells
        for i,x in enumerate(row): cells[i].text=str(x)
    for row in t.rows:
        for cell in row.cells:
            for p in cell.paragraphs:
                p.paragraph_format.space_after=Pt(0)
                for r in p.runs: r.font.size=Pt(font)
    return t
def page(): doc.add_page_break()

# PAGE 1
title("VOIZ Pacer Incident — Root Cause & Remediation Report",
      "Parts A and B | Incident INC-2411 | Lender A collections campaign | 24 November 2026")
h("1. Executive summary")
para("The incident was not caused by a single defect. A combination of uncaught call timeouts, non-atomic scheduling and dispatch, a missing global rate-control strategy, an incorrect calling-window boundary, and inadequate PII-safe logging caused the pacer to lose throughput and violate borrower-protection expectations. Infrastructure amplified the application defects through short SQS visibility timeout, weak health checks, aggressive CPU-based scale-out/scale-in, and unsafe task termination.")
para("The original simulator baseline processed only 1,966 of 8,000 borrowers, recorded 852 vendor 429 responses, and ended with all 40 concurrency slots stranded. It also recorded 102 duplicate dials within ten minutes, 229 dials after a promise-to-pay (PTP), 244 borrowers over the attempt cap, 179 attempts consumed without a dial, and 4,744 log lines containing phone numbers.")
para("The Part B changes materially improve borrower safety and recovery: all four post-fix scenarios report zero duplicate dials, zero post-PTP dials, zero borrowers over the attempt cap, zero stuck in-progress records, zero attempts burned without a dial, and zero phone-number log lines. However, the rate-limit target and strict 19:00 boundary are not fully met in the recorded runs. These are explicitly retained as open defects; the report does not claim full incident closure.")
h("2. Scope, constraints and method")
bullets([
"Part A: reproduce and explain symptoms, identify misleading incident-thread claims, surface masked and unreported defects, and tie findings to code, logs and metrics.",
"Part B: implement application-layer fixes and regression tests. The protected files pacer/telephony.py (vendor simulation) and sim/report.py (measurement harness) were not modified.",
"Implementation constraint: Python standard library plus pytest; preserve the simulator-facing Dispatcher and Scheduler constructor signatures; keep sim/run_campaign.py unmodified.",
"Verification: original baseline plus four post-fix simulator scenarios (seed 7, seed 42, three scheduler replicas, and 5% hang rate). Full unit suite: 14 tests passed."
])
h("3. Baseline reproduction")
table(["Baseline metric","Original result"],[
("Borrowers / dials placed","8,000 / 1,966"),
("Vendor 429s / reached RPC / PTP borrowers","852 / 530 / 213"),
("Never dialed / stuck in progress","7,187 / 40"),
("Duplicate dials / dials after PTP","102 / 229"),
("Borrowers over attempt cap","244"),
("Attempts burned without a dial","179"),
("Phone-number log lines","4,744"),
("Latest dial","16:51:30.838950 IST"),
("Out-of-window dials","0 — masked by slot exhaustion")
])
para("Baseline capacity collapse: hourly dials fell from 839 at 08:00 to 475 at 09:00, 253 at 10:00, 150 at 11:00, and 27 at 16:00; there were no dials from 17:00 onward. The 40 dispatcher errors matched the 40 stuck borrowers and 40 occupied slots. The baseline’s zero out-of-window count was therefore not evidence of compliance: the pacer stopped dialing before the boundary bug could become visible.")
page()

# PAGE 2
h("4. Part A — symptom-by-symptom root cause analysis")
table(["Incident symptom","Root cause and evidence","Relevant code"],[
("Throughput collapsed; restart temporarily helped",
"Carrier-hung INVITEs exceeded the 600s wait_for timeout. TimeoutError escaped without releasing the slot or recovering borrower/attempt state. Forty leaks exhausted all 40 slots; restart recreated the in-memory pool.",
"dispatcher.py:31–58, 70–79; telephony.py:73–77; slots.py:15–27"),
("Duplicate calls, PTP callbacks and excess attempts",
"Scheduler used an unclaimed pending-row SELECT. Replicas enqueued the same borrowers; queue watermark was checked independently. Dispatcher check-then-act was non-atomic and failed to reject done/PTP, future retry, and max-attempt borrowers. SQS visibility timeout 60s was shorter than calls (up to 600s).",
"store.py:77–90; scheduler.py:36–43; dispatcher.py:27–35; infra/main.tf:25,119"),
("Calls after 19:00 IST",
"Compliance used an inclusive hour comparison (<= 19), allowing 19:00–19:59; it ignored minute/second and timezone normalization. Dispatcher did not re-check compliance at dial time, so queued work could start after close.",
"compliance.py:7–9; dispatcher.py:26–43; scheduler.py:34–35"),
("Attempts burned on 429 / no actual dial",
"Attempt count incremented before vendor call. A 429 produced no call/CDR but did not refund the attempt; retry was immediate, creating a tight loop. No proactive client-side rate limiter existed. Timeout also consumed an attempt.",
"dispatcher.py:33,44–49; telephony.py:47–48,58–64; config.py"),
("Borrower PII in logs",
"Dispatcher logged borrower name, phone and amount due; logging setup had no redaction filter. CloudWatch retained container stdout without scrubbing or configured retention.",
"dispatcher.py:37–38,55,61; logging_utils.py:5–14; infra/main.tf:129–136"),
("Health green; calls cut off during scale-in",
"Container health check was unconditional exit 0. CPU was inflated by retry loops, scaling tasks multiplied local workers/concurrency and schedulers. Scale-in sent SIGTERM with 30s stop timeout; service lacked graceful drain, cutting active calls.",
"infra/main.tf:107,116,124–128,154–177; main.py:28–33"),
("Public DB, wrong region, unbounded logs",
"RDS was public and DB SG allowed 0.0.0.0/0:5432; resources were pinned to us-east-1 rather than ap-south-1; CloudWatch log retention was unset.",
"infra/main.tf:14–16,34–39,58,68–70,114,133")
], font=7.0)
h("5. Cascading failure and hidden compliance defect")
para("The slot leak masked the calling-window bug. Baseline dialing stopped at 16:51, before the 19:00 boundary. Once timeout cleanup was fixed, the simulator could run later and expose the inclusive 19:00–19:59 condition. This is why the baseline out_of_window_dials=0 was misleading. The post-fix runs now show that a second, narrower boundary race remains: a dial can pass the final compliance check and reach the vendor after the cutoff due to subsequent DB writes and the vendor’s 0.15-second simulated pre-check delay.")
h("6. Claims in INCIDENT.md that were wrong or misleading")
table(["Claim","Assessment","Why it is misleading"],[
("“Nothing is stuck in the DB.”","Wrong","Baseline had 40 in_progress borrowers and 40 unfinished call_attempts; the query likely ignored in_progress rows."),
("LLM latency caused the collapse.","Red herring","Offline simulator reproduces the collapse; telephony path contains no LLM call. Throughput was already falling before the reported 10:30 latency change."),
("Raise max_concurrency from 40 to 120.","Wrong / unsafe","Trunk is licensed for 40 concurrent channels and vendor cap is 30 starts per rolling minute. More local workers multiply 429 bursts; it does not increase licensed capacity."),
("Health checks were green all day.","Misleading","exit 0 only proved the shell could run; it did not check DB, worker progress, free slots or dial throughput.")
])
page()

# PAGE 3
h("7. Part A — additional findings not explicitly reported")
bullets([
"SlotPool.release() was not exception-safe: in_use could underflow, notification used fire-and-forget event-loop tasks, and there was no async context-manager interface.",
"Database indexes were missing for due-borrower scans and borrower attempt lookups, increasing query cost as campaign tables grow.",
"No lease TTL existed for queued or in_progress borrowers. A hard task kill could strand state indefinitely.",
"Secrets were present in .env / Terraform, and Docker COPY . . with no .dockerignore could package environment files, logs, tests and infrastructure into the image.",
"main.py did not wire all injected environment settings, workers could diverge from MAX_CONCURRENCY, and there was no robust Windows signal fallback or real liveness/readiness check.",
"Task and execution IAM roles were shared and wildcarded (Action='*', Resource='*'); ECS tasks ran in public subnets with public IPs and no explicit task security group.",
"RDS lacked encryption, Multi-AZ, backups, deletion protection and enforced TLS; the DB instance was undersized for production workload.",
"Container base image and ECR tag were mutable; process ran as root and had no meaningful Docker HEALTHCHECK.",
"Existing tests were insufficient: they did not exercise the 19:00 boundary, timeout slot cleanup, multi-replica claims, 429 attempt rollback, or PII redaction."
])
h("8. Part B — selected design decisions and trade-offs")
h("8.1 Duplicate prevention: atomic database claim + lease")
para("Options considered: (A) atomic DB claim with lease and conditional state transition; (B) leader-elected single scheduler; (C) SQS FIFO or in-memory deduplication. Chosen: A. Scheduler atomically transitions pending→queued with a 300s lease; dispatcher atomically claims eligible pending/queued rows into in_progress with a 720s lease and revalidates status, retry time and attempt cap. A reaper recovers expired leases. This works across replicas and at-least-once queue delivery. A leader alone cannot prevent duplicate SQS delivery; an in-memory set is not shared across pods; FIFO deduplication is time-bounded and does not replace state validation.")
h("8.2 Rate limiting: proactive sliding window + rollback + backoff")
para("Options considered: (A) proactive sliding-window limiter plus no-burn rollback and jitter; (B) reactive exponential backoff only; (C) static per-pod quota split. Chosen: A in the simulator. The local limiter reserves up to 30 starts per 61 simulated seconds. If a 429 still occurs, the attempt is marked rate_limited, attempts is rolled back, and retry is delayed by 5s plus jitter; no immediate queue re-enqueue occurs. Limitation: an in-process limiter is not global across ECS tasks. Production must use Redis Lua keyed by trunk_id, or a safe static quota per pod until Redis is available.")
h("8.3 Slot safety: semaphore context manager + timeout cleanup + lease reaper")
para("Options considered: (A) asyncio.Semaphore with async with and explicit timeout/cancellation handling plus DB lease reaper; (B) manually release in every exception branch; (C) remove dial timeout. Chosen: A. Context-manager release is structurally reliable for normal exceptions/cancellation; DB lease TTL covers process death. Manual branches are fragile; removing timeout allows a hung INVITE to occupy a channel for an hour.")
page()

# PAGE 4
h("9. Part B — implementation summary")
table(["File / component","Change delivered","Purpose"],[
("pacer/config.py","Added rate_limit_per_min=30, rate_window_s=61, rate_limit_backoff_s=5, queue_lease_s=300, in_progress_lease_s=720, window_end_buffer_s=0.","Central, tunable limits and lease configuration."),
("pacer/compliance.py","IST normalization; half-open [08:00,19:00); configurable end buffer; next_window_start().","Correct timezone and exact cutoff semantics."),
("pacer/slots.py","Semaphore-backed pool, underflow guard, async context manager.","Prevent leaked/negative concurrency slots."),
("pacer/rate_limiter.py","New SimClock-aware sliding-window limiter with asyncio.Lock.","Smooth local call starts."),
("pacer/retry.py","Added timeout to RETRYABLE.","Timed-out calls can be rescheduled."),
("pacer/store.py","Lease column/indexes; atomic claim_due and try_claim_for_dial; rollback_rate_limited; lease reaper; clear leases on transitions.","DB is source of truth for ownership and recovery."),
("pacer/scheduler.py","Reap leases, check compliance, bound queue by headroom, atomically claim due rows.","Prevent overlapping scheduler enqueues."),
("pacer/dispatcher.py","Atomic dial claim, slot context manager, rate limiter, post-wait compliance check, timeout/429/cancel handling, PII-free messages.","Protect call lifecycle and borrower state."),
("pacer/logging_utils.py","PIIRedactingFilter for phone, name and due fields.","Defense-in-depth log redaction."),
("pacer/main.py","Windows-compatible signal handling, RATE_LIMIT_PER_MIN environment configuration, DB-aware health/readiness and graceful drain.","More reliable service lifecycle and health reporting.")
], font=7.0)
h("10. Compliance interpretation and assumption")
para("The brief asks whether a call beginning at 18:58 and ending at 19:04 is compliant. The implemented default is a hard dial-start cutoff in Asia/Kolkata: starts are allowed in [08:00:00, 19:00:00), with window_end_buffer_s=0. This matches the simulator audit of CDR started_at. If the lender requires calls to finish by 19:00, set window_end_buffer_s=600 (the configured dial timeout) to stop new starts at 18:50. This assumption requires written confirmation from Lender A Compliance and Predixion Legal; it is not a legal conclusion.")
h("11. Regression tests added / verified")
bullets([
"19:00 boundary and timezone normalization; queued item blocked outside window.",
"SlotPool releases after exception; hung call releases slot and reschedules.",
"Three scheduler replicas claim each due borrower once; stale duplicate after PTP is not dialed.",
"429 response does not burn attempts or immediately requeue.",
"Expired lease recovery; PII redaction of phone, borrower name and amount due."
])
para("Verification result: python -m pytest -v — 14 passed. The test suite covers the listed regressions; simulator evidence below is a separate end-to-end check.")
page()

# PAGE 5
h("12. Part B — simulator before/after evidence")
para("Baseline is the unmodified seed-7 campaign (8,000 borrowers, concurrency 40, two scheduler replicas, 2% hang rate). Post-fix results below are the four actual runs captured on 28-Nov-2026. Do not interpret the guide’s target values as achieved results.")
table(["Metric","Baseline","Seed 7","Seed 42","3 replicas","5% hang"],[
("Dials placed","1,966","11,853","11,667","11,621","10,768"),
("Vendor 429s","852","36","37","106","29"),
("Never dialed","7,187","0","3","12","1"),
("Stuck in progress","40","0","0","0","0"),
("Duplicate dials <10m","102","0","0","0","0"),
("Dials after PTP","229","0","0","0","0"),
("Over attempt cap","244","0","0","0","0"),
("Out-of-window dials","0*","1","0","0","1"),
("Attempts burned w/o dial","179","0","0","0","0"),
("Phone numbers in logs","4,744","0","0","0","0")
], font=6.9)
para("*Baseline out-of-window=0 is masked: the run stopped at 16:51 due to exhausted slots. Post-fix seed 7 and 5% hang runs each recorded one late start (19:00:00.511680 and 19:00:00.981240 IST respectively). Seed 42 and three-replica runs had zero late starts.")
h("12.1 Commands and saved artifacts")
bullets([
"python -m sim.run_campaign --seed 7 --log logs/after_s7.log --json out/after_s7.json",
"python -m sim.run_campaign --seed 42 --log logs/after_s42.log --json out/after_s42.json",
"python -m sim.run_campaign --seed 7 --replicas 3 --log logs/after_r3.log --json out/after_r3.json",
"python -m sim.run_campaign --seed 7 --hang-rate 0.05 --log logs/after_h05.log --json out/after_h05.json"
])
h("12.2 Interpretation")
para("The largest safety improvements are consistent across all four scenarios: duplicate dials, post-PTP dials, over-cap borrowers, stuck in_progress rows, burned attempts without a dial, and PII-bearing log lines are all zero. Dials placed rose from 1,966 to 10,768–11,853. The baseline had 852 429s; the post-fix runs still have 29–106, so the zero-429 target is not met. The three-replica run has the highest 429 count (106), supporting the known limitation that the current limiter is process-local rather than shared across pods.")
para("The two late starts demonstrate a residual time-of-check/time-of-use window between the dispatcher's final check, DB operations and vendor dial start. A five-second pre-check margin was applied, but it did not eliminate every boundary spillover in these runs. This needs a stricter dial-start reservation/guard or a configurable safety buffer and another complete verification cycle.")
page()

# PAGE 6
h("13. Outstanding risks, corrective actions and conclusion")
h("13.1 Part B acceptance status")
table(["Requirement","Status","Evidence / next action"],[
("No duplicate or post-PTP calls","Met in tested scenarios","0 in all four reports; retain DB conditional claim."),
("Attempt cap and no-burn behavior","Met in tested scenarios","0 over-cap and 0 burned-without-dial; retain regression test."),
("Timeout/lease/slot recovery","Met in tested scenarios","0 stuck_in_progress; 5% hang test also zero stuck."),
("PII redaction","Met in tested scenarios","0 phone-bearing log lines; keep filter at logging boundary."),
("Zero vendor 429s","Not met","29–106 per run; deploy shared Redis Lua limiter keyed by trunk_id and test multi-pod aggregate starts."),
("Strict 19:00 dial cutoff","Not met in all runs","Two scenarios each show one late dial; enforce margin at actual dial-start boundary and test 18:59:59.9 / 19:00 edges."),
("Throughput target ~12k–13.5k","Not consistently met","Runs range 10,768–11,853; 5% hangs reduce capacity. Validate trunk/channel and vendor start-rate limits before increasing concurrency.")
], font=7.0)
h("13.2 Multi-pod production considerations")
bullets([
"Keep RDS/Postgres as the authoritative state store. Use SELECT ... FOR UPDATE SKIP LOCKED / UPDATE ... RETURNING for claims and conditional transitions; retain lease expiry and reaper.",
"Replace the in-process sliding-window limiter with Redis Lua atomic sliding-window reservations per trunk/vendor. A static per-pod split (e.g. 15/min for two fixed tasks) is only a temporary fallback and must be recalculated on scaling.",
"Local SlotPool limits one process only. Introduce a shared trunk-channel lease/governor or fixed task capacity allocation so aggregate concurrent calls never exceed 40 licensed channels.",
"Set SQS visibility timeout above maximum call lifecycle and renew visibility while work is active; use DLQ and idempotent borrower/attempt identifiers.",
"Do not treat CPU as the dial-rate control signal. Scale workers only within shared channel and vendor-rate budgets; queue age and available licensed capacity are safer signals."
])
h("13.3 Final conclusion")
para("Part A establishes that INC-2411 was a compound application/infrastructure failure, with timeout slot leaks as the first-order throughput collapse and non-atomic state handling as the source of duplicate and post-PTP calls. Part B adds atomic claims and leases, exception-safe slot handling, retry and rate-limit controls, compliance checks, PII redaction, service health improvements and regression coverage. The recorded evidence demonstrates major improvement and robust borrower-state invariants under the tested seeds and scenarios. It does not yet demonstrate a clean zero-429 outcome or a universally clean 19:00 cutoff. Those two gaps must remain explicit release blockers until the shared limiter and dial-boundary guard are implemented and re-verified.")
para("Scope note: this document covers Parts A and B only. Part C (Terraform, Docker, AWS alarms/cost and production drain validation) and Part D (full 50-lender target architecture and roadmap) are not represented as completed here.")
 
docx_path=out/"VOIZ_Pacer_Report_Parts_A_B_6_Pages.docx"
doc.save(docx_path)

# Markdown counterpart with concise but complete content, page separators for six-page structure
md = """# VOIZ Pacer Incident — Root Cause & Remediation Report
**Parts A and B | Incident INC-2411 | Lender A collections campaign | 24 November 2026**

## 1. Executive summary
The incident was a compound application/infrastructure failure. Uncaught call timeouts leaked all 40 concurrency slots; non-atomic scheduling and dispatch created duplicate and post-PTP calls; attempts were consumed on vendor 429s; compliance used an inclusive 19:00 boundary; and logs contained borrower PII. Infrastructure amplified the defects through a 60-second SQS visibility timeout, unconditional health checks, CPU-driven scaling and unsafe task termination.

Baseline (8,000 borrowers): 1,966 dials, 852 vendor 429s, 40 stuck in-progress borrowers, 102 duplicate dials, 229 dials after PTP, 244 borrowers over attempt cap, 179 attempts burned without a dial, and 4,744 phone-bearing log lines. Post-fix runs show strong improvements in borrower-state safety, but **non-zero 429s and two late dials remain unresolved**.

### Scope and constraints
- Part A: reproduce, explain each symptom, debunk misleading claims, identify masked and unreported defects.
- Part B: fix application root causes and add regression tests.
- `pacer/telephony.py` and `sim/report.py` were not modified. Python stdlib + pytest only; simulator entrypoint and constructor signatures preserved.
- Verification: `python -m pytest -v` → **14 passed**.

### Baseline metrics
| Metric | Baseline |
|---|---:|
| Borrowers / dials placed | 8,000 / 1,966 |
| Vendor 429s / reached RPC / PTP | 852 / 530 / 213 |
| Never dialed / stuck in progress | 7,187 / 40 |
| Duplicate dials / dials after PTP | 102 / 229 |
| Over attempt cap / attempts burned without dial | 244 / 179 |
| Phone-bearing log lines | 4,744 |
| Latest dial | 16:51:30.838950 IST |
| Out-of-window dials | 0 (masked by slot exhaustion) |

Baseline hourly dials fell from 839 at 08:00 to 475 at 09:00, 253 at 10:00, 150 at 11:00 and 27 at 16:00; none occurred after 17:00. The 40 dispatcher errors matched 40 occupied slots and 40 stuck borrowers.

---

## 2. Part A — root cause analysis

| Symptom | Root cause and evidence | Code references |
|---|---|---|
| Throughput collapsed; restart temporarily helped | Hung INVITEs exceeded the 600s `wait_for`; `TimeoutError` escaped without slot release or borrower/attempt cleanup. Forty leaks exhausted 40 slots. | `dispatcher.py:31–58,70–79`; `telephony.py:73–77`; `slots.py:15–27` |
| Duplicate calls, post-PTP dials, attempt-cap violations | Scheduler selected pending rows without claiming them; replicas enqueued duplicates. Watermark check raced. Dispatcher used non-atomic check-then-act and omitted done/PTP, retry-time and attempt-cap checks. SQS visibility timeout (60s) was shorter than calls (up to 600s). | `store.py:77–90`; `scheduler.py:36–43`; `dispatcher.py:27–35`; `infra/main.tf:25,119` |
| Calls after 19:00 | Inclusive `<= 19` hour check admitted the full 19:00–19:59 hour; minutes/seconds/timezone were ignored. Dispatcher did not re-check at dial time. | `compliance.py:7–9`; `dispatcher.py:26–43`; `scheduler.py:34–35` |
| Attempts burned on 429/no dial | Attempts incremented before vendor call; 429 produced no call/CDR but was not rolled back. Immediate retry created a tight loop; no proactive limiter existed. | `dispatcher.py:33,44–49`; `telephony.py:47–48,58–64` |
| PII in logs | Dispatcher logged name, phone and amount due; logging had no redaction filter; CloudWatch retention was unbounded. | `dispatcher.py:37–38,55,61`; `logging_utils.py:5–14`; `infra/main.tf:129–136` |
| Green health; calls cut off at scale-in | Health check was `exit 0`. 429 CPU spin caused scaling and multiplied local workers. 30s ECS stop timeout plus no SIGTERM drain cut active calls. | `infra/main.tf:107,116,124–128,154–177`; `main.py:28–33` |
| Public DB, wrong region, unbounded logs | Public RDS and `0.0.0.0/0:5432`; resources in `us-east-1` rather than `ap-south-1`; no log retention. | `infra/main.tf:14–16,34–39,58,68–70,114,133` |

### Masked failure and misleading claims
The slot leak stopped the baseline at 16:51, masking the 19:00–19:59 compliance defect. Once slots were recovered, late-window behavior became observable.

- “Nothing is stuck in DB” — wrong: baseline had 40 `in_progress` borrowers and 40 unfinished attempts.
- LLM p95 latency caused the collapse — red herring: offline simulator reproduces it and the telephony path contains no LLM call; throughput fell before 10:30.
- Raise concurrency from 40 to 120 — unsafe: trunk has 40 licensed channels and vendor cap is 30 starts/min; more local workers amplify 429s.
- Health checks were green — misleading: `exit 0` did not check DB, worker progress, free slots or dial throughput.

### Additional unreported findings
Unsafe `SlotPool.release()` could underflow and used fire-and-forget loop tasks; missing indexes slowed due scans; no lease TTL stranded borrowers after task death; `.env` secrets and broad Docker build context risked image leakage; `main.py` ignored some injected settings and lacked real health endpoints/signal handling; IAM was wildcard and shared; RDS lacked encryption/Multi-AZ/backups/TLS; ECS tasks used public subnets/public IPs; image tags were mutable and process ran as root; original tests missed boundary, timeout, concurrency, 429 and PII regressions.

---

## 3. Part B — design options and selected decisions

### Duplicate prevention (multi-pod)
**Options:** (A) atomic DB claim + lease + conditional state transition; (B) leader-elected scheduler; (C) SQS FIFO or in-memory dedup set. **Chosen: A.** Scheduler claims pending→queued with a 300s lease; dispatcher conditionally claims eligible queued/pending→in_progress with a 720s lease; expired leases are reaped. It works across replicas and at-least-once delivery. A leader alone cannot prevent duplicate queue delivery; in-memory sets are pod-local; FIFO dedup is time-bounded and does not replace DB state validation.

### Rate limiting and 429 handling
**Options:** (A) proactive sliding window + rollback + jitter; (B) reactive exponential backoff only; (C) static per-pod quota. **Chosen: A** for the simulator. Local limiter reserves up to 30 starts per 61s. If a 429 still occurs, the attempt is marked `rate_limited`, attempt count is rolled back, and retry is delayed 5s + jitter without immediate requeue. **Limitation:** this limiter is process-local. Production requires Redis Lua shared across pods, keyed by `trunk_id`; static per-pod split is only a temporary fallback.

### Slot leaks and crash recovery
**Options:** (A) semaphore + `async with` + explicit timeout/cancellation handling + DB lease reaper; (B) manual release in each exception branch; (C) remove dial timeout. **Chosen: A.** Context-manager release handles normal failures safely; DB lease TTL covers hard process death. Manual branches are fragile; removing timeout lets a hung INVITE occupy a channel for an hour.

### Compliance assumption
Default is a hard dial-start cutoff in IST: `[08:00:00, 19:00:00)`, with `window_end_buffer_s=0`, matching the simulator’s `started_at` audit. If calls must finish by 19:00, use a 600s buffer (no new starts after 18:50). Lender A Compliance and Predixion Legal must confirm this interpretation.

---

## 4. Part B — implementation and regression coverage

| Component | Delivered change |
|---|---|
| `config.py` | Added 30/min, 61s window, 5s backoff, 300s queue lease, 720s in-progress lease, configurable end buffer. |
| `compliance.py` | IST normalization, half-open window, configurable buffer, next-window calculation. |
| `slots.py` | Semaphore, underflow guard, async context manager. |
| `rate_limiter.py` | New SimClock-aware sliding-window limiter with async lock. |
| `retry.py` | Added `timeout` to retryable outcomes. |
| `store.py` | Lease column/indexes, atomic claims, rollback on 429, lease reaper, clear leases on state transitions. |
| `scheduler.py` | Reap leases, check window, queue headroom, atomic claims. |
| `dispatcher.py` | Atomic claim, slot context manager, rate limiter, compliance re-check, timeout/429/cancellation handling, PII-free logs. |
| `logging_utils.py` | PII redaction filter for phone/name/due. |
| `main.py` | Windows-compatible signal handling, env rate limit, DB-aware health/readiness, graceful drain. |

Regression tests cover: exact 19:00 boundary/timezone, queued item blocked outside window, slot release after exception, hung-call reschedule, three-replica atomic claims, stale PTP duplicate rejection, 429 no-burn/no-tight-loop, lease recovery, and PII redaction. Full suite: **14 passed**.

---

## 5. Part B — simulator verification results

| Metric | Baseline | Seed 7 | Seed 42 | 3 replicas | 5% hang |
|---|---:|---:|---:|---:|---:|
| Dials placed | 1,966 | 11,853 | 11,667 | 11,621 | 10,768 |
| Vendor 429s | 852 | 36 | 37 | 106 | 29 |
| Never dialed | 7,187 | 0 | 3 | 12 | 1 |
| Stuck in progress | 40 | 0 | 0 | 0 | 0 |
| Duplicate dials <10m | 102 | 0 | 0 | 0 | 0 |
| Dials after PTP | 229 | 0 | 0 | 0 | 0 |
| Over attempt cap | 244 | 0 | 0 | 0 | 0 |
| Out-of-window dials | 0* | 1 | 0 | 0 | 1 |
| Attempts burned without dial | 179 | 0 | 0 | 0 | 0 |
| Phone-bearing log lines | 4,744 | 0 | 0 | 0 | 0 |

`*` Baseline zero is masked by the slot collapse at 16:51. The late dials were `19:00:00.511680` (seed 7) and `19:00:00.981240` (5% hang). Seed 42 and 3-replica runs had zero late dials.

Commands/artifacts:
- `--seed 7` → `out/after_s7.json`
- `--seed 42` → `out/after_s42.json`
- `--seed 7 --replicas 3` → `out/after_r3.json`
- `--seed 7 --hang-rate 0.05` → `out/after_h05.json`

### Interpretation
Safety invariants improved consistently: zero duplicates, post-PTP calls, over-cap borrowers, stuck rows, burned attempts and PII-bearing logs in all four scenarios. Dials increased from 1,966 to 10,768–11,853. But 429s remain 29–106; the 3-replica run is worst (106), consistent with process-local rather than shared rate limiting. Two runs have one late start, exposing a residual check-to-dial race despite a five-second pre-check margin.

---

## 6. Acceptance status and remaining work

| Requirement | Status |
|---|---|
| Duplicate / post-PTP protection | Met in four tested scenarios |
| Attempt cap / no-burn | Met in four tested scenarios |
| Timeout / lease / slot recovery | Met; zero stuck rows, including 5% hang run |
| PII redaction | Met in four tested scenarios |
| Zero vendor 429s | **Not met** — implement Redis Lua shared limiter by trunk and re-run multi-pod tests |
| Strict 19:00 cutoff | **Not met in all runs** — guard actual dial-start boundary or add safety buffer; repeat boundary tests |
| 12k–13.5k dials/day target | **Not consistently met** — 10,768–11,853; validate shared trunk and rate constraints before raising concurrency |

### Multi-pod production implications
RDS/Postgres remains the source of truth with `FOR UPDATE SKIP LOCKED`/conditional updates. Use Redis Lua for shared per-trunk rate reservations; local slot pools also need a shared trunk-channel governor or fixed per-task capacity allocation. Set SQS visibility above the call lifecycle and renew while work is active; add DLQ and idempotent attempt IDs. Do not autoscale purely on CPU; cap aggregate starts and licensed channels.

### Conclusion and scope
Part A identifies timeout slot leaks as the primary throughput failure and non-atomic state handling as the cause of duplicate and post-PTP dials, with infrastructure amplification. Part B materially improves borrower-state safety and observability, but the remaining 429s and late starts are release blockers pending shared rate limiting and a final dial-boundary guard. **This report covers Parts A and B only; Parts C and D are not claimed as complete.**
"""
md_path=out/"REPORT_Parts_A_B.md"
md_path.write_text(md, encoding="utf-8")
print(docx_path, md_path)
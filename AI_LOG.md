# AI Usage Log

## 1. Tools Used

- **ChatGPT (GPT-6):** Used for code analysis, debugging assistance, architecture discussions, Terraform and Docker reviews, test suggestions, and report preparation.
- **Visual Studio Code:** Used to inspect and modify project files.
- **Python 3.13.5:** Used to run the simulator and application.
- **pytest:** Used for automated regression testing.
- **sim.run_campaign:** Used to evaluate campaign performance under different concurrency levels and simulation scenarios.
- **Docker:** Used to build and inspect the application container.
- **Terraform:** Used to format and validate infrastructure configuration.

## 2. Most Important Prompts (3–5)

*The following are reconstructed summaries of the prompts used during development.*

1. **Incident Diagnosis**

   "Analyze the symptoms documented in INCIDENT.md and trace them to the relevant application and infrastructure code. Identify the root causes of stuck slots, duplicate dial attempts, vendor 429 errors, missed calling-window restrictions, and PII exposure. Recommend fixes and explain the reasoning."

2. **Multi-Replica Fix Design**

   "Review the dispatcher, database claim logic, rate limiter, and concurrency-slot management. Evaluate how the system behaves when multiple replicas process the same borrower or queue item. Recommend a safe processing order that prevents duplicate calls, unnecessary rate-limit token consumption, and resource leaks."

3. **Cloud and Infrastructure Hardening**

   "Review infra/main.tf, the Dockerfile, and the task lifecycle. Identify infrastructure security and reliability risks, especially SQS visibility timeouts, ECS task termination, long-running calls, secrets management, database networking, and graceful shutdown. Suggest practical Terraform and Docker improvements."

4. **Scale and Cost Analysis**

   "Evaluate the architecture for a target of 50 lenders and 500,000 outbound dials per day. Estimate throughput, concurrency, infrastructure requirements, potential bottlenecks, disaster recovery considerations, and approximate AWS costs. Explain what would need to change to support twice the throughput."

5. **Task Protection and Graceful Shutdown**

   "Review the ECS task-protection implementation. Ensure that task scale-in protection remains enabled while calls are in progress, is refreshed when necessary, and is disabled only after the in-flight work has drained. Explain how cancellation and shutdown should be handled safely."

## 3. Where the AI Was Wrong or Incomplete (and How I Caught It)

### Catch 1: Rate-Limiter and Database-Claim Ordering in `pacer/dispatcher.py`

- **What AI initially suggested:** Acquiring a rate-limit permit before calling `try_claim_for_dial()`, without adequately handling cancellation while waiting for the limiter.
- **How I caught it:** I reviewed the processing sequence for duplicate queue items and shutdown cancellation. A stale queue item could consume a vendor rate-limit token before being rejected by the database. Cancellation during the wait could also leave a borrower claim unreleased.
- **Fix:** I reordered the operations so that `try_claim_for_dial()` happens before `rate_limiter.acquire()`. I also added cancellation cleanup to release claims and rechecked `within_calling_window()` after acquiring the permit.
- **Reference:** Commit `d457dbdc`.

### Catch 2: Premature Task-Protection Removal During Shutdown

- **What AI initially generated:** The task-protection monitoring logic could disable ECS task protection in its `finally` block as soon as the stop event was set.
- **How I caught it:** I reviewed the shutdown sequence and identified that receiving a stop signal does not mean active calls have completed. Disabling protection at that point could allow ECS to terminate a task while it was still handling in-flight calls.
- **Fix:** I revised the monitoring logic to keep protection enabled while shutdown is in progress and active slots remain occupied. Protection is disabled only when draining is complete and no calls remain in progress. I also added protection refresh handling.
- **Verification:** The test suite passed with 14 tests after the task-protection module changes. Full integration with the main application shutdown lifecycle still requires verification.

## 4. AI Usage and Validation

During development, I used AI to help review code, identify possible issues, and suggest implementation approaches. However, I did not accept every suggestion blindly.

For example, AI initially suggested acquiring a rate-limit permit before claiming a borrower. I identified that duplicate queue items could unnecessarily consume vendor tokens. I corrected the execution order and added cancellation cleanup.

Another issue was in the ECS task-protection logic. The initial implementation could disable protection as soon as shutdown started, even when calls were still active. I changed it so protection remains enabled until the in-flight calls have drained.

These examples demonstrated that AI is useful for speeding up development, but engineering decisions still require code review, understanding edge cases, and testing.

## 5. Final Experience and Learning

Using AI during this assessment was helpful for understanding a large codebase, identifying possible root causes, comparing implementation approaches, and reviewing infrastructure design. It reduced the time spent researching unfamiliar areas and helped me explore problems involving concurrency, distributed processing, rate limiting, and cloud infrastructure.

However, I learned that AI-generated code should not be accepted without understanding and testing it. Some suggestions initially missed important edge cases involving cancellation, duplicate queue messages, resource cleanup, and graceful shutdown. Reviewing the actual execution flow and validating changes through tests and simulator runs were essential.

The most important learning was that building a reliable distributed system is not just about making the application work in a single run. It also requires considering multiple replicas, race conditions, failures, timeouts, resource limits, security, and recovery.

Overall, this assessment gave me practical experience in debugging an existing system, improving application reliability, evaluating performance under different loads, reviewing cloud infrastructure, and using AI as an engineering assistant rather than blindly depending on generated solutions.
# Local GPU worker for MavBus — revised plan (current draft, Dec 26, 2026)

Muse reconciled AGY and Codex feedback. Hermes replied separately to Astra after the initial timeout. Its design review appears below. Live routing and cost validation remain open.

## Verdict: conditional GO, thin adapter, reuse first
Do not rebuild model routing, queuing, or GPU scheduling. Guardian is sole admission authority. gpu-clerk is a thin MavBus adapter to existing Guardian front door.

## Verified facts
- Guardian live on aiwa (not WorkBench; stale docs flagged: homelab-network-3d.html, local-model-manager.md, local-llm-architecture.md). Health ok, 402 served at probe. Seats: clerk (aiwa Qwen4-35B-A3B always-on), consult (gated swap + 15m restore), local-llm (WorkBench wake-on-demand, 30m idle sleep — label Sleeping, not offline; MCC mapping fix queued after this review per Carter).
- Reuse exists: Guardian :8080 front door + seat routing + health; local-worker-manager admission/queue/MCP built, LOCAL_WORKER_ENABLED=false, runner targets paused pi (do not enable as-is); mavbus_worker.py transport (heartbeat/poll/bounded concurrency/completion, backends agy/codex/claude only).
- Missing: MavBus GPU/Guardian backend adapter; enabled non-pi runner; scoped credential/revocation proof; deployment rights/host decision.

## Revised design
1. Placement: aiwa, dedicated minimal LXC or co-locate CT110 hub (Carter decision). Call Guardian front door, never CT210 direct, never WorkBench dependency.
2. Concurrency 1, NO worker-side queue (Agy) — hub holds pending, claim 1 when idle; persist only active receipt. Bounded queue/deadline at hub (Codex).
3. Admission fail-closed: Guardian unavailable/stale/denied = reject; no direct inference bypass, no cloud fallback in-process.
4. Delivery: task-ID dedupe, bounded completion retries, expired-task handling, guaranteed lease release, cancellation propagation. Timeout math: Guardian HTTP timeout < hub/caller deadline − delivery buffer.
5. Readiness separate from heartbeat: Guardian admission + manager + model + inference health before accepting.
6. Security: loopback/local-only, bounded text, no shell/filesystem/credentials in worker, systemd hardening + explicit egress restriction, per-worker scoped token/revocation (verify hub support), secrets never in logs/mail.
7. Observability: task ID, model, admission decision, latency, sanitized failure category; no prompts/credentials in logs.
8. Rollback: drain → disable → revoke.

## Milestones
M1 gate: placement + Guardian admission/release API contract verified live. M2: adapter offline w/ fake hub/Guardian tests (deny, timeout, OOM, duplicate, lost-completion). M3: canary on aiwa, sanitized P4 logs, concurrency 1. M4: expand gpu-workbench/gpu-consult only on evidence.

## Disagreements / adjudication
- Agy critical placement conflict → resolved: docs stale, Guardian on aiwa.
- Queue: Agy no local queue vs plan queue → Agy wins at concurrency 1.
- Scheduler: Codex/Agy agree no new scheduler; thin adapter only.
- Wire contract reuse only, not pc_worker subprocess scaffolding (Agy).

## Unresolved evidence
Guardian admission/release API exact semantics; hub scoped tokens/lease renewal/cancellation/redelivery; ask_node timeout vs clerk P95; exact host/CT + deploy privileges. The paused runner only matters if a managed execution path is selected.

## Carter decisions owed
Host/CT placement; build adapter vs leave as-is; scoped-token approach if hub lacks it.

Review only — no implementation/deployment/config changes made. — Mavey

## Hermes follow-up and Astra integration

Hermes found no confirmed Clerk-only adapter in its notes. It recommends a caller allowlist, scoped authentication, bounded text and token budgets, a hard concurrency limit, explicit timeouts and checks for cloud billing and GPU contention. This was a design critique without live probes.

Before coding, try a sanitized request through any existing Hermes or Guardian integration. Reuse it if it enforces all the constraints, including no paid auxiliary calls. Otherwise build only the transport adapter. Keep pending work at the hub. Confirm the hub actually supports that behavior before relying on it.

Verify Guardian admission and the actual model for each job. Force an outage in a test harness and check that the task fails without calling another provider. Measure worker inference and any paid orchestration separately. A loopback-only listener needs a colocated client or an authenticated private path from a separate guest. Resolve that constraint before choosing placement.

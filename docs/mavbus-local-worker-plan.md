# Local GPU worker for MavBus

Proposed 2026-12-26 · First release covers read-only text inference.

## Decision

Reuse Llama Guardian for GPU placement, admission, model swaps and idle management. Add a dedicated MavBus worker with a single local inference client. Reuse the bus protocol from the Mac worker. Keep its cloud CLI fallback loop out of this process.

The first task should be a self-contained summary of supplied P4 test logs. Subsequent candidates are classification, extraction, drafting and diff reviews. Local execution covers the worker's inference. An Astra caller still spends credits on its own planning, context and review. Batch inputs once and return concise evidence. A deterministic MavBus client can also submit routine jobs directly.

## Milestones

1. **Verify deployment assumptions.** Through MavBus, compare the installed hub and Guardian versions with the local sources. Confirm registration, scoped worker credential, task lease and completion semantics, cancellation and timeout limits. Confirm the active Guardian listener, route policy, aliases and response headers with a tiny real Clerk request. A models listing alone cannot prove inference. Record the actual serving ID and GPU placement alongside Guardian's request record. Check that the hub permits a dedicated worker identity.
2. **Build the adapter offline.** In the owning MavBus worker repository add a standalone worker and fake hub and Guardian tests. Use a proposed node named `gpu-clerk` with `ask` and `readonly`. Keep the existing target selection API. Map that identity to `clerk` in administrator configuration. Only accept bounded text, with no shell, filesystem tools, remote URL fetching, credentials in prompts or model selection through prompt text. Start with one in-flight job, an independent heartbeat, a finite queue and a deadline short enough to report failure before the caller times out.
3. **Enforce local execution.** Prefer an unprivileged service on AIWA beside Guardian, using its loopback listener after verification. Restrict outbound access to the MavBus hub and Guardian. Confirm Guardian itself routes the allowed seat only to local backends. Exclude provider credentials, external agent CLIs and cloud auxiliary processing. Disable redirects. Send a bounded non-streaming chat completion with reasoning disabled for Clerk. Verify the returned seat, served model and request ID against the route policy. Treat missing evidence, unexpected substitution or upstream errors as explicit failures. A header alone cannot prove physical GPU placement. Correlate with backend telemetry during validation.
4. **Handle interruption.** Persist the task ID and delivery state with short retention. Retry delivery of a completed result without repeating inference. Treat an interrupted submission with unknown outcome as indeterminate until reconciled. Expire stale work, back off when Guardian is busy and report unavailable when the budget expires. Never retry through a cloud provider. Store only operational metadata in logs. Review existing bus and Guardian content retention before processing sensitive material.
5. **Canary on AIWA.** After local tests, use an authorized MavBus worker with deployment capability to stage a separate service. Keep existing agents and default routes intact. Verify heartbeats during a slow call, restart recovery, authentication failure, duplicate delivery, saturation, cancellation, wrong model, missing headers, Guardian outage and a blocked external destination. Compare a small fixed set of sanitized P4 logs against known answers. Require accurate counts and actions, no invented saves, no duplicate completion, and zero external inference calls. Record latency, queue wait, served model and error counts. Confirm the existing agents still work.
6. **Expand after evidence.** Add `gpu-workbench` for `local-llm` after checking wake time, memory gates and forwarding metadata. Add `gpu-consult` only after confirming swap policy, input support and approved scheduling. Consult and Clerk share the Radeon. Reject a Consult response silently served by Clerk. Keep the Workbench independent. For future file or tool jobs, evaluate Guardian's managed worker admission and existing runner restrictions separately.

## Handoff and rollback

First implementation deliverable is the isolated Clerk adapter, contract tests, service template, and a canary report. A successful task returns a bounded answer with a compact receipt containing the task ID, route, served model, Guardian request ID and elapsed time. If the hub accepts only text, keep the receipt in a versioned JSON reply. Keep local-only failure visible to the caller for an explicit escalation decision.

Rollback by removing the new target from callers, draining or expiring its work, stopping its unit and revoking its dedicated registration. Verify the node disappears after heartbeat expiry and existing Guardian requests still succeed.

## Implementation references

- [Guardian route selection and response evidence](../qwen-queue/fleet_router.py)
- [Guardian proxy and queue](../qwen-queue/llama-guardian.py)
- [Managed worker boundary](../LOCAL-WORKER-MANAGER.md)
- Mac protocol references in `~/.mavbus/pc_worker.py` and `~/.mavbus/mavbus_mcp.py`. Confirm live compatibility before implementation.

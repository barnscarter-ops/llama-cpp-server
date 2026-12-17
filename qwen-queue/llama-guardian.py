"""
llama-guardian — on-demand lifecycle manager for llama-server.

ARCHITECTURE
============
This proxy owns port 8080 (where MCC points its local-LLM requests).
It forwards everything to llama-server, which listens on the
internal port 8081 (loopback only, not exposed).

Five jobs:
  1. STREAMING PROXY — port 8080 → 8081, preserving SSE token streams.
  2. PRE-WARM       — when MCC (3000) comes online, start llama so it's
                      hot before the first real request.
  3. IDLE REAPER    — stop llama after IDLE_TIMEOUT_MIN of no activity.
  4. LOCAL QUEUE    — ask Hermes whether a bounded coding task should enter
                      a durable, single-worker local-model queue.
  5. RAM GATE       — refuse a cold start while available RAM is below
                      GUARDIAN_MIN_FREE_RAM_GB (default 8) so a model load
                      can never push a leaking box into swap.

WHY A PROXY (not a process watcher)
===================================
MCC connects directly to port 8080. If llama is stopped and a request
arrives, the connection is refused instantly — no chance to start llama.
The proxy intercepts at the port level so it can cold-start on demand.

MCC needs ZERO changes — it keeps hitting localhost:8080.

PM2 LIFECYCLE
=============
  - local-llm:     registered STOPPED. This guardian controls its lifecycle.
                   autorestart=true so it recovers from crashes while running,
                   but never auto-starts on boot.
  - llama-guardian: auto-starts on boot (this file). ~40MB RAM.

DEPENDENCIES
============
Python 3.10+, aiohttp.  (Both already installed on this system.)
"""

import asyncio
import hmac
import json
import logging
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import aiohttp
from aiohttp import ClientError, ClientTimeout, web

from guardian_queue import CANONICAL_LOCAL_ROUTE, HermesDecider, HermesDecisionError, JobStore, QueueJob, admission_only
import aiwa_swap
import cloud_backend
import cloud_gate
import guardian_env
import dispatch_paths
import fleet_router
import guardian_alerts
import interactive
import jev_selector
import model_registry
import model_slots
import qwen_session
import task_dispatch
from qwen_approvals import ApprovalError, ApprovalStore, qwen_approval_enabled
from guardian_worker_descriptor import build_worker_descriptor
from guardian_workers import (
    is_worker_job,
    profiles_as_api,
    run_worker,
    worker_policies,
    WorkerCancelled,
    validate_worker_submission,
    workers_enabled,
)
from fleet_router import (
    LEGACY_MODEL_ALIASES,
    SERVING_IDS,
    extract_model_from_body,
    fleet_default_seat,
    fleet_router_enabled,
    guardian_error,
    handle_aiwa_completion,
    is_glm_metadata_get,
    is_v1_models_get,
    llama_offline_response,
    seat_for_model,
    seats_snapshot,
    served_headers,
    synthetic_v1_models_response,
)

# ─────────────────────────────────────────────────────────────────────────────
#  CONFIG — tune here. All times in seconds unless noted.
# ─────────────────────────────────────────────────────────────────────────────

LLAMA_HOST = "127.0.0.1"          # llama-server binds loopback only (internal)
LLAMA_PORT = 8081                 # llama-server internal port
PROXY_HOST = "0.0.0.0"            # guardian listens on all interfaces (Tailscale)
PROXY_PORT = 8080                 # where MCC connects (unchanged)

# Listener watchdog. asyncio's proactor accept loop CLOSES the listening socket
# on any OSError from accept() (see CPython proactor_events.py, "Accept failed
# on a socket" → sock.close()) and never re-arms it. One aborted inbound
# connection therefore kills 8080 permanently while the process stays alive —
# background tasks keep the event loop running, so PM2 still reports "online"
# and never restarts. That is exactly what happened 2026-08-09 22:24:10:
# WinError 64 (ERROR_NETNAME_DELETED) on accept, then a live guardian with a
# dead front door until it was restarted by hand. Since PROXY_HOST is 0.0.0.0
# for Tailscale, any LAN client aborting a handshake can trigger it.
LISTENER_POLL_S = 15              # how often to confirm 8080 still accepts
LISTENER_FAIL_THRESHOLD = 2       # consecutive probe failures before acting
LISTENER_REARM_MAX = 3            # failed re-arms before exiting for PM2

# Services whose startup should trigger a llama pre-warm.
# When one of these ports transitions down→up, we start llama in the
# background so it's hot by the time a real request arrives.
PREWARM_PORTS = [3000]            # 3000 = MCC. 3012 (customer-chat/maverickforge) migrated to AIWA — cloud DeepSeek via hermes gateway, no longer local.
PREWARM_POLL_S = 5                # how often to check prewarm ports

# Local reasoning loops can fail to self-terminate: a stuck trajectory burns the
# whole token budget and returns finish_reason=length (verified 2026-08-04 —
# tripling the cap reproduced the identical failures). A nudged seed takes a
# different trajectory and almost always completes. Applies only to
# non-streaming chat completions; streams can't be retried mid-flight.
LENGTH_RETRY_MAX = 2              # extra attempts after a finish_reason=length

IDLE_TIMEOUT_MIN = 30             # stop llama after this many idle minutes
# Allow override for testing (e.g. IDLE_TIMEOUT_MIN=1 to test the reaper fast)
if os.environ.get("IDLE_TIMEOUT_MIN"):
    IDLE_TIMEOUT_MIN = int(os.environ["IDLE_TIMEOUT_MIN"])
IDLE_POLL_S = 60                  # how often the reaper checks

# Minimum seconds between a llama stop and the next start. The R9700's Windows
# driver TDR'd (bugcheck 0x116 in amdkmdag.sys, 2026-08-06) when a model load
# began seconds after a ~26GB VRAM teardown. Give the driver time to finish
# unwinding before we load again. Cold-start callers just see the friendly
# 503 warming response a little longer — nothing breaks.
STOP_START_COOLDOWN_S = int(os.environ.get("STOP_START_COOLDOWN_S", "45"))

HEALTH_PATH = "/v1/models"        # llama endpoint we poll to confirm it's up
# Cold-load reality check (measured 2026-08-10, Q5_K_M 25GB on R9700):
#   warm page cache      ~17s
#   cold page cache      ~100-120s   ← blew the old 60s timeout, orphaned 26GB
#   cold + RAM pressure  ~13min      (21:14 start; codex session had RAM pegged)
# 300s covers the honest cold case. The pathological case is handled by
# stop-on-timeout below — never leave a loading orphan behind.
HEALTH_TIMEOUT_S = int(os.environ.get("GUARDIAN_HEALTH_TIMEOUT_S", "300"))
HEALTH_POLL_S = 1                 # how often to poll while waiting

# GPU placement probe. 2026-08-11: after hard llama teardowns the AMD Vulkan
# ICD can wedge while Device Manager still shows the R9700 healthy. llama then
# silently falls back to CPU, loads fine, answers /v1/health 200 — and serves
# ~10 t/s. A health check cannot see this, so after every successful start we
# time a short generation. Threshold RECALIBRATED 2026-08-21 for the 4060 Ti
# CUDA + GLM-4.7-Flash: healthy GPU is ~60-90 t/s steady-state, CPU fallback
# ~10. The old R9700 threshold of 40 was too tight — the probe's fixed
# per-generation overhead (~25ms) flapped a 2-token reply right at 40, so a
# healthy start read 24-40 and was falsely stopped. 20 sits cleanly between
# CPU ~10 and even VRAM-pressured GPU ~24+. Set to 0 to disable the probe.
GPU_PROBE_MIN_TPS = float(os.environ.get("GUARDIAN_GPU_PROBE_MIN_TPS", "20"))
GPU_PROBE_TIMEOUT_S = 30          # CPU worst case: ~128 gen tokens at 10 t/s + prompt (~13s)

# RAM safety net for cold starts. 2026-08-24: the 870 sat at 30-31/31 GB with
# NO llama process running — a kernel NtFC (ntfs.sys FCB) nonpaged-pool leak
# from Claude Desktop/Cowork on Win11 26200 (anthropics/claude-code #55361).
# Loading GLM on top (~10 GB mapped GGUF + WDDM backing commit) is what tipped
# the box into swap and RAM alarms, and a load under RAM pressure has taken
# 13 min before (see HEALTH_TIMEOUT_S). The load *is* the damage, so refuse it
# up front: when available physical RAM is below this many GiB the guardian
# does not start llama, logs why, and answers a friendly 503 (llama_ram_low)
# instead of the usual "warming" one. Only a reboot frees the leaked pool.
# A refused pre-warm is not retried — the next real request re-checks.
# Set to 0 to disable the check.
MIN_FREE_RAM_GB = float(os.environ.get("GUARDIAN_MIN_FREE_RAM_GB", "8"))
GIB = 1024 ** 3

PM2_APP = "local-llm"              # PM2 process name for llama-server (R9700 Vulkan build)

guardian_env.load()  # secrets file must be read before the constants below

# Hermes-decided durable job queue.  It is intentionally loopback-only by
# default because the guardian also listens on Tailscale-facing interfaces.
QUEUE_DB_PATH = os.environ.get(
    "GUARDIAN_QUEUE_DB", str(Path(__file__).resolve().parent.parent / "logs" / "guardian-queue.sqlite3")
)
QUEUE_MAX_REQUEST_BYTES = int(os.environ.get("GUARDIAN_QUEUE_MAX_REQUEST_BYTES", str(2 * 1024 * 1024)))
QUEUE_MAX_RESULT_BYTES = int(os.environ.get("GUARDIAN_QUEUE_MAX_RESULT_BYTES", str(2 * 1024 * 1024)))
QUEUE_MODEL_ALIAS = os.environ.get("GUARDIAN_QUEUE_MODEL", "local-llm")
QUEUE_ALLOW_REMOTE = os.environ.get("GUARDIAN_QUEUE_ALLOW_REMOTE", "false").lower() == "true"
QUEUE_AUTH_TOKEN = os.environ.get("GUARDIAN_QUEUE_TOKEN", "")
# Separate from the queue token: queue clients (agents, Hermes) must not be able to approve their own Qwen loads.
QWEN_APPROVAL_TOKEN = os.environ.get("GUARDIAN_QWEN_APPROVAL_TOKEN", "")
QUEUE_JOB_TIMEOUT_S = max(30, int(os.environ.get("GUARDIAN_QUEUE_JOB_TIMEOUT_S", "900")))
CONSULT_IDLE_RESTORE_S = int(os.environ.get("CONSULT_IDLE_RESTORE_S", "0"))  # 0 = never restore
# Hermes is admission control only (admit or reject). It never picks a model, a seat or a
# destination. When disabled (default) jobs for a local seat always enqueue.
def hermes_decider_enabled() -> bool:
    return os.environ.get("HERMES_DECIDER_ENABLED", "false").strip().lower() in {
        "true",
        "1",
        "yes",
    }

# ─────────────────────────────────────────────────────────────────────────────
#  LOGGING
# ─────────────────────────────────────────────────────────────────────────────

_stdout_handler = logging.StreamHandler(sys.stdout)
_stdout_handler.setLevel(logging.INFO)
_stderr_handler = logging.StreamHandler(sys.stderr)
_stderr_handler.setLevel(logging.WARNING)
logging.basicConfig(
    level=logging.INFO,
    handlers=[_stdout_handler, _stderr_handler],
    format="%(asctime)s %(levelname)-7s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
# aiohttp access log is noisy — silence it, we log transitions ourselves.
logging.getLogger("aiohttp.access").setLevel(logging.WARNING)
log = logging.getLogger("guardian")

# ─────────────────────────────────────────────────────────────────────────────
#  SERVED-MODEL OF RECORD
# ─────────────────────────────────────────────────────────────────────────────


class ServedTracker:
    """In-process per-seat served-model of record (X-Guardian-* on responses).

    Incremented when a completion response is fully handed back to the caller
    (streaming counts on stream finish), success only. Surfaced on
    /__guardian/health and /__guardian/seats so Chief can record which model
    actually served a job instead of bracketing the seat occupant.
    """

    SEATS = ("glm", "clerk", "consult")

    def __init__(self) -> None:
        self.total = 0
        self.seats: dict[str, dict] = {
            seat: {
                "count": 0,
                "last_model_id": None,
                "last_at": None,
                "last_request_id": None,
            }
            for seat in self.SEATS
        }

    def record(self, seat: str, model_id: str | None, request_id: str | None) -> None:
        entry = self.seats[seat]
        entry["count"] += 1
        entry["last_model_id"] = model_id
        entry["last_at"] = datetime.now(timezone.utc).isoformat()
        entry["last_request_id"] = request_id
        self.total += 1

    def snapshot(self) -> dict:
        return {
            "served_total": self.total,
            "served": {seat: dict(entry) for seat, entry in self.seats.items()},
        }


# ─────────────────────────────────────────────────────────────────────────────
#  GUARDIAN STATE
# ─────────────────────────────────────────────────────────────────────────────


class Guardian:
    """Holds the shared state that the proxy + background tasks coordinate on."""

    def __init__(self) -> None:
        # Active in-flight request count. The idle reaper will NOT stop llama
        # while this is > 0 — protects mid-generation requests.
        self.active_requests = 0

        # Epoch seconds of the last completed request. Seeded to "now" so we
        # don't immediately reap a freshly-booted llama that hasn't been hit.
        self.last_request_time = time.time()

        # Serialize llama start attempts. If 3 requests arrive while llama is
        # cold, only ONE pm2 start fires; the others wait on this lock.
        self.start_lock = asyncio.Lock()

        # llama.cpp is configured with --parallel 1. This lock serializes both
        # normal proxied generations and Hermes-approved queued work.
        self.generation_lock = asyncio.Lock()

        # Cached "is llama up" state. Avoids hammering the health endpoint
        # on every single proxied request.
        self._llama_up = False

        # Timestamp of the last enforcer stale-PID recovery. Prevents the
        # enforcer from entering a kill loop when transient PID mismatches
        # occur during model load (child processes, MTP draft contexts, etc.).
        self.last_enforcer_recovery = 0.0

        # Epoch seconds of the last successful llama stop. Every start path
        # waits out STOP_START_COOLDOWN_S from this mark (see _gpu_cooldown)
        # so the AMD driver never sees a rapid VRAM unload→load cycle.
        self.last_stop_time = 0.0

        self.job_store = JobStore(QUEUE_DB_PATH)
        self.approvals = ApprovalStore(self.job_store.connection)
        self.task_store = task_dispatch.TaskStore(self.job_store.connection)
        self.alerts = guardian_alerts.AlertStore(self.job_store.connection)
        self.dispatch_paths = dispatch_paths.DispatchPathCounter()
        self.hermes_decider = HermesDecider()
        self.queue_event = asyncio.Event()
        # One wake-up event per model queue (GUARDIAN_PER_MODEL_QUEUES); sharing one event would lose wake-ups.
        self.queue_events: dict[str, asyncio.Event] = {}
        # At most one queued worker runs. These handles let cancellation stop
        # the actual process tree before the durable row becomes terminal.
        # Keyed by job id: per-model queues can run one worker per model at once.
        self.active_workers: dict[str, dict] = {}

        # AIWA activity clocks (fleet router). Never used by the GLM idle reaper.
        self.last_aiwa_activity = 0.0
        self.last_aiwa_consult_activity = 0.0

        # Served-model-of-record counters (X-Guardian-* response headers).
        self.served = ServedTracker()

        # RAM safety net bookkeeping (see MIN_FREE_RAM_GB). Surfaced on
        # /__guardian/health so an operator can see *why* the model stays down.
        self.ram_refusals = 0
        self.last_ram_refusal: dict | None = None
        # Why the most recent ensure_llama_started() returned False:
        # "ram_low" | "gpu_placement" | "health_timeout" | None.
        self.last_start_failure: str | None = None

    @property
    def llama_target(self) -> str:
        """Base URL of the backing llama-server (local loopback or remote Workbench seat daemon)."""
        remote = workbench_seat_url()
        if remote:
            return remote
        return f"http://{LLAMA_HOST}:{LLAMA_PORT}"

    async def is_llama_up(self) -> bool:
        """Inference-ready probe of the backing llama-server.

        A plain TCP connect is NOT sufficient: llama-server opens its listening
        socket before the GGUF finishes mmap-loading into VRAM, and answers
        503 ("Loading model") to any completion sent in that window. Hitting
        /v1/health (the canonical llama-server load-status endpoint) and
        requiring HTTP 200 ensures we only treat the server as up once it can
        actually serve generations. This is what makes the queue's cold-start
        path reliable. See llama.cpp docs: /v1/health returns 503 while
        `loading`/`downloading`, 200 {"status":"ok"} when `ready`.
        """
        client = getattr(self, "_client", None)
        if client is None:
            # Defensive: should never happen post-startup, but never block.
            return False
        try:
            async with client.get(
                f"{self.llama_target}/v1/health",
                headers=workbench_seat_headers(),
                timeout=ClientTimeout(total=2.0),
            ) as resp:
                return resp.status == 200
        except (ClientError, asyncio.TimeoutError, OSError):
            return False

    async def wait_until_llama_up(self, timeout: float = HEALTH_TIMEOUT_S) -> bool:
        """Poll llama until it accepts connections or timeout. Returns success."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if await self.is_llama_up():
                self._llama_up = True
                return True
            await asyncio.sleep(HEALTH_POLL_S)
        return False


guardian = Guardian()


# ─────────────────────────────────────────────────────────────────────────────
#  PM2 HELPERS
# ─────────────────────────────────────────────────────────────────────────────


def workbench_seat_url() -> str | None:
    """Optional remote Workbench 4060 Ti seat daemon URL when guardian runs on AIWA."""
    raw = os.environ.get("WORKBENCH_SEAT_URL", "").strip().rstrip("/")
    return raw or None


def workbench_seat_headers() -> dict[str, str]:
    """Bearer header for the remote Workbench seat daemon (empty in local Windows mode)."""
    tok = os.environ.get("WORKBENCH_SEAT_TOKEN", "").strip()
    if tok and workbench_seat_url():
        return {"Authorization": f"Bearer {tok}"}
    return {}


async def _remote_seat_post(path: str, *, payload: dict | None = None, timeout_s: float = 30.0) -> tuple[int, dict | None, str]:
    """POST to the remote Workbench seat daemon. Returns (status_code, json_body_or_None, raw_text)."""
    base = workbench_seat_url()
    client = getattr(guardian, "_client", None)
    if not base or client is None:
        return 0, None, "remote seat client unavailable"
    try:
        async with client.post(
            f"{base}{path}",
            json=payload or {},
            headers=workbench_seat_headers(),
            timeout=ClientTimeout(total=timeout_s),
        ) as resp:
            raw = await resp.text()
            try:
                data = json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                data = None
            return resp.status, data, raw
    except (ClientError, asyncio.TimeoutError, OSError) as exc:
        return 0, None, str(exc)


async def pm2(action: str) -> tuple[bool, str]:
    """Run a pm2 start/stop command (or delegate to remote Workbench seat daemon when on AIWA)."""
    if workbench_seat_url():
        endpoint = "/__seat/wake" if action == "start" else "/__seat/sleep"
        status, data, raw = await _remote_seat_post(
            endpoint,
            payload={"reason": f"guardian:{action}"},
            timeout_s=HEALTH_TIMEOUT_S + 30 if action == "start" else 30.0,
        )
        ok = status == 200 and (data or {}).get("status") == "ok"
        if ok and action == "stop":
            guardian.last_stop_time = time.time()
            guardian._llama_up = False
        log.info(f"remote seat {endpoint} -> status={status} ok={ok}")
        return ok, raw[:300]
    try:
        proc = await asyncio.create_subprocess_exec(
            *_pm2_cmd(action),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out_bytes = await proc.communicate()
        stdout = out_bytes[0].decode(errors="replace").strip() if out_bytes[0] else ""
        success = proc.returncode == 0
        if success and action == "stop":
            guardian.last_stop_time = time.time()
        log.info(f"pm2 {action} {PM2_APP} -> rc={proc.returncode}")
        return success, stdout
    except Exception as e:
        log.error(f"pm2 {action} failed: {e}")
        return False, str(e)


def _pm2_cmd(action: str) -> list[str]:
    """Build the pm2 command for the current platform.

    On Windows, npm installs shims as <name>.cmd batch wrappers. Python's
    subprocess can't execute these via the bare name (it doesn't consult
    PATHEXT), so we look up the .cmd path once and reuse it.
    """
    if sys.platform == "win32":
        # Resolve once, cache on the function attribute.
        if not hasattr(_pm2_cmd, "_pm2_exe"):
            import shutil

            pm2_path = shutil.which("pm2") or shutil.which("pm2.cmd")
            if not pm2_path:
                raise FileNotFoundError(
                    "pm2 not found on PATH (looked for pm2 / pm2.cmd)"
                )
            _pm2_cmd._pm2_exe = pm2_path
            log.info(f"resolved pm2 executable: {pm2_path}")
        return [_pm2_cmd._pm2_exe, action, PM2_APP]
    return ["pm2", action, PM2_APP]


def _pm2_exe_path() -> str:
    """Resolved pm2 executable path (uses same cache as _pm2_cmd)."""
    if sys.platform == "win32":
        if not hasattr(_pm2_cmd, "_pm2_exe"):
            import shutil
            pm2_path = shutil.which("pm2") or shutil.which("pm2.cmd")
            if not pm2_path:
                raise FileNotFoundError("pm2 not found on PATH")
            _pm2_cmd._pm2_exe = pm2_path
        return _pm2_cmd._pm2_exe
    return "pm2"


def _pm2_get_llama_pid() -> tuple[str, int]:
    """Query PM2 for local-llm's status and PID.

    Source of truth for the single-llama enforcer. Returns (status, pid):
      - status: 'online' | 'stopped' | 'errored' | 'unknown'
      - pid: PM2-tracked PID, or 0 if not online
    """
    if workbench_seat_url():
        log.info("single-llama enforcer disabled on AIWA (delegated to remote workbench-seat daemon)")
        return
    import subprocess
    try:
        creationflags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        result = subprocess.run(
            [_pm2_exe_path(), "jlist"],
            capture_output=True, text=True, timeout=10,
            creationflags=creationflags,
        )
        data = json.loads(result.stdout)
        for app in data:
            if app.get("name") == PM2_APP:
                env = app.get("pm2_env") or {}
                status = env.get("status", "unknown")
                pid = int(app.get("pid") or 0)
                return status, pid
        return "unknown", 0
    except Exception as e:
        log.warning(f"pm2 jlist failed: {e}")
        return "unknown", 0


def _llama_pids() -> list[int]:
    """Return every running llama-server PID without relying on PM2 state."""
    if workbench_seat_url():
        log.info("single-llama enforcer disabled on AIWA (delegated to remote workbench-seat daemon)")
        return
    import subprocess

    result = subprocess.run(
        ["tasklist", "/FI", "IMAGENAME eq llama-server.exe", "/FO", "CSV", "/NH"],
        capture_output=True, text=True, timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    pids = []
    for line in result.stdout.strip().split("\n"):
        parts = line.replace('"', '').split(",")
        if len(parts) >= 2 and parts[1].strip().isdigit():
            pids.append(int(parts[1].strip()))
    return pids


def _llama_listener_pid() -> int | None:
    """Return the PID listening on llama's internal port, if there is one."""
    if workbench_seat_url():
        log.info("single-llama enforcer disabled on AIWA (delegated to remote workbench-seat daemon)")
        return
    import subprocess

    result = subprocess.run(
        ["netstat", "-ano", "-p", "tcp"],
        capture_output=True, text=True, timeout=10,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    for line in result.stdout.splitlines():
        fields = line.split()
        if (
            len(fields) >= 5
            and fields[3].upper() == "LISTENING"
            and fields[1].endswith(f":{LLAMA_PORT}")
            and fields[4].isdigit()
        ):
            return int(fields[4])
    return None


async def _gpu_cooldown(reason: str) -> None:
    """Wait out STOP_START_COOLDOWN_S since the last llama stop.

    The R9700 Windows driver TDR'd on a fast VRAM unload→load cycle; every
    start path funnels through here so that can't recur. No-op when the last
    stop is old (the common case).
    """
    remaining = STOP_START_COOLDOWN_S - (time.time() - guardian.last_stop_time)
    if remaining > 0:
        log.info(f"GPU cooldown: waiting {remaining:.0f}s before start ({reason})")
        await asyncio.sleep(remaining)


async def _gpu_placement_ok(reason: str) -> bool:
    """Confirm a freshly started llama is generating at GPU speed.

    Sends one tiny non-streaming completion straight to 8081 and reads
    timings.predicted_per_second. Only a *confirmed slow* generation returns
    False — probe errors or missing timings assume OK, so a flaky probe can
    never take down a healthy server.
    """
    if GPU_PROBE_MIN_TPS <= 0:
        return True
    payload = {
        "model": QUEUE_MODEL_ALIAS,
        "messages": [{"role": "user", "content": "Write the numbers 1 through 50, one per line."}],
        "max_tokens": 128,
        "stream": False,
    }
    try:
        async with guardian._client.post(
            f"{guardian.llama_target}/v1/chat/completions",
            json=payload,
            headers=workbench_seat_headers(),
            timeout=ClientTimeout(total=GPU_PROBE_TIMEOUT_S),
        ) as resp:
            body = await resp.json()
    except Exception as e:
        log.warning(f"GPU placement probe errored ({reason}): {e} — assuming OK")
        return True
    tps = ((body or {}).get("timings") or {}).get("predicted_per_second")
    if tps is None:
        log.warning(f"GPU placement probe: no timings in response ({reason}) — assuming OK")
        return True
    if tps >= GPU_PROBE_MIN_TPS:
        log.info(f"GPU placement probe OK ({reason}): {tps:.1f} t/s")
        return True
    log.critical(
        f"GPU placement probe FAILED ({reason}): {tps:.1f} t/s < {GPU_PROBE_MIN_TPS} — "
        f"llama is almost certainly on CPU (wedged AMD Vulkan ICD; Device Manager "
        f"will still show the card healthy). Recovery: double "
        f"`pnputil /restart-device` on the R9700 instance, see "
        f"benchmarks/bench-q4-vs-q5-perf-20260811.md"
    )
    return False


def _available_ram_bytes() -> int | None:
    """Physical RAM the OS could hand out right now, or None if unknown.

    Windows: GlobalMemoryStatusEx.ullAvailPhys (Task Manager's "Available").
    It already excludes leaked nonpaged pool, which is exactly the case this
    guards against. Elsewhere: /proc/meminfo MemAvailable.
    """
    if sys.platform == "win32":
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return int(status.ullAvailPhys)
        return None
    try:
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return None


def ram_ok_for_cold_start(reason: str) -> tuple[bool, int | None]:
    """Gate a cold start on available RAM. Returns (allowed, available_bytes).

    A refusal is logged at WARNING with the operator hint, counted, and kept
    in guardian.last_ram_refusal for /__guardian/health. An unknown reading
    never blocks — this is a safety net, not a dependency.
    """
    if MIN_FREE_RAM_GB <= 0:
        return True, None
    available = _available_ram_bytes()
    if available is None:
        log.warning(f"RAM check unavailable ({reason}) — allowing cold start")
        return True, None
    if available >= MIN_FREE_RAM_GB * GIB:
        return True, available
    guardian.ram_refusals += 1
    guardian.last_ram_refusal = {
        "time": datetime.now(timezone.utc).isoformat(),
        "reason": reason,
        "available_gb": round(available / GIB, 2),
        "min_free_gb": MIN_FREE_RAM_GB,
    }
    log.warning(
        f"REFUSING cold start ({reason}): {available / GIB:.1f} GB RAM available "
        f"< {MIN_FREE_RAM_GB:g} GB minimum. Loading the model now would push this box "
        f"into swap. On the 870 this usually means the NtFC nonpaged-pool leak "
        f"(Claude Desktop/Cowork) is back — check the Pool Nonpaged Bytes counter; "
        f"only a reboot frees it. Override: GUARDIAN_MIN_FREE_RAM_GB=0."
    )
    return False, available


def ram_snapshot() -> dict:
    """RAM gate status for /__guardian/health."""
    available = _available_ram_bytes()
    allowed = (
        MIN_FREE_RAM_GB <= 0 or available is None or available >= MIN_FREE_RAM_GB * GIB
    )
    return {
        "available_gb": round(available / GIB, 2) if available is not None else None,
        "min_free_gb": MIN_FREE_RAM_GB,
        "cold_start_allowed": allowed,
        "refusals": guardian.ram_refusals,
        "last_refusal": guardian.last_ram_refusal,
    }


def start_failure_message() -> str:
    """Human-readable reason for the last failed ensure_llama_started()."""
    if guardian.last_start_failure == "ram_low":
        refusal = guardian.last_ram_refusal or {}
        return (
            f"Local model was not started: {refusal.get('available_gb')} GB RAM free "
            f"< {MIN_FREE_RAM_GB:g} GB minimum (GUARDIAN_MIN_FREE_RAM_GB)."
        )
    if guardian.last_start_failure == "gpu_placement":
        return "Local model loaded on CPU fallback and was stopped (GPU placement probe failed)."
    if guardian.last_start_failure == "workbench_offline":
        return "Workbench PC 4060 Ti seat is offline or unreachable."
    return "Local model did not become healthy before the queue timeout."


async def ensure_llama_started(reason: str) -> bool:
    """Start llama if it's down. Dedups concurrent starts via a lock.

    Returns True if llama is (or became) up within the health-check window.
    """
    # Fast path: already up.
    if await guardian.is_llama_up():
        return True

    # Remote Workbench seat mode (guardian running on AIWA): delegate RAM gate,
    # PM2 wake, and GPU placement probe to the Windows workbench-seat-daemon.
    if workbench_seat_url():
        async with guardian.start_lock:
            if await guardian.is_llama_up():
                guardian._llama_up = True
                return True
            log.info(f"waking remote Workbench seat ({reason})...")
            status, data, raw = await _remote_seat_post(
                "/__seat/wake",
                payload={"reason": reason},
                timeout_s=HEALTH_TIMEOUT_S + 30,
            )
            if status == 200 and (data or {}).get("status") == "ok":
                guardian._llama_up = True
                guardian.last_request_time = time.time()
                guardian.last_start_failure = None
                log.info(f"remote Workbench seat is up ({reason})")
                return True
            code = (data or {}).get("code") or (data or {}).get("status")
            if code == "ram_low":
                guardian.ram_refusals += 1
                guardian.last_ram_refusal = (data or {}).get("ram") or {
                    "time": datetime.now(timezone.utc).isoformat(),
                    "reason": reason,
                    "available_gb": (data or {}).get("available_gb"),
                    "min_free_gb": MIN_FREE_RAM_GB,
                }
                guardian.last_start_failure = "ram_low"
            elif code == "gpu_placement":
                guardian.last_start_failure = "gpu_placement"
            elif status == 0:
                guardian.last_start_failure = "workbench_offline"
                log.warning(f"remote Workbench seat unreachable ({reason}): {raw[:160]}")
            else:
                guardian.last_start_failure = "health_timeout"
                log.warning(f"remote Workbench wake failed ({reason}): status={status} body={raw[:160]}")
            return False

    # Slow path: serialize. Only one caller actually issues pm2 start;
    # everyone else waits on the lock, then re-checks.
    async with guardian.start_lock:
        # Re-check inside the lock — a concurrent caller may have started it.
        if await guardian.is_llama_up():
            log.info(f"llama already up ({reason}) — started by concurrent caller")
            return True

        pm2_status, pm2_pid = _pm2_get_llama_pid()
        if pm2_status == "online" and pm2_pid > 0:
            # PM2 has already launched llama, but the model has not finished
            # loading yet. `pm2 start` would restart that in-flight load.
            log.info(
                f"llama is already loading ({reason}; pm2 pid={pm2_pid}) — waiting"
            )
        else:
            allowed, _ = ram_ok_for_cold_start(reason)
            if not allowed:
                guardian.last_start_failure = "ram_low"
                return False
            await _gpu_cooldown(reason)
            log.info(f"starting llama ({reason})...")
            await pm2("start")

        # Wait for llama to finish loading the model (the slow part).
        if await guardian.wait_until_llama_up():
            if not await _gpu_placement_ok(reason):
                # Serving 10 t/s off a CPU fallback is worse than being down:
                # every queue job would burn its timeout. Fail loudly instead.
                await pm2("stop")
                guardian.last_start_failure = "gpu_placement"
                return False
            # A guardian may have been alive while llama was idle for hours.
            # Treat a completed cold start (including a pre-warm) as activity
            # so the idle reaper grants the fresh server its full window.
            guardian.last_request_time = time.time()
            guardian.last_start_failure = None
            log.info(f"llama is up ({reason})")
            return True
        # Stop what we started. Without this, a load that outlives the health
        # window keeps loading unowned and parks ~26GB of commit on the box
        # until the idle reaper fires (observed 2026-08-10, twice: the model
        # finished loading ~50s after the caller had already been failed).
        # We hold start_lock here, so no concurrent caller is mid-start.
        log.error(
            f"llama failed to come up within {HEALTH_TIMEOUT_S}s ({reason}) — "
            f"stopping the in-flight load so it cannot orphan"
        )
        await pm2("stop")  # pm2() stamps last_stop_time, so cooldown applies
        guardian.last_start_failure = "health_timeout"
        return False


# ─────────────────────────────────────────────────────────────────────────────
#  STREAMING PROXY  (port 8080 → 8081)
# ─────────────────────────────────────────────────────────────────────────────

# Hop-by-hop headers that must not be forwarded (RFC 7230 §6.1).
# The proxy is the connection terminator on both sides, so these reset.
HOP_BY_HOP = frozenset(
    h.lower()
    for h in (
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    )
)


WARMING_MSG = (
    "The local model is loading onto the GPU. "
    "Wait ~20–40 seconds and send your request again."
)


def warming_response(extra=None) -> web.Response:
    """Friendly 503 for cold-start — not a scary error code dump."""
    msg = WARMING_MSG if not extra else f"{WARMING_MSG} ({extra})"
    return web.json_response(
        {
            "error": {
                "message": msg,
                "type": "llama_warming",
                "code": "llama_warming",
            },
            "message": msg,
        },
        status=503,
        headers={"Retry-After": "30"},
    )


def ram_low_response(available_bytes: int | None) -> web.Response:
    """Friendly 503 when the RAM safety net refused to start the model."""
    have = f"{available_bytes / GIB:.1f} GB" if available_bytes is not None else "too little"
    msg = (
        f"The local model was NOT started: only {have} of RAM is free and it needs "
        f"{MIN_FREE_RAM_GB:g} GB to load safely. Close memory-heavy apps — or reboot if "
        f"the kernel nonpaged pool is leaking — then send your request again."
    )
    return web.json_response(
        {
            "error": {
                "message": msg,
                "type": "llama_ram_low",
                "code": "llama_ram_low",
                "available_gb": round(available_bytes / GIB, 2) if available_bytes is not None else None,
                "min_free_gb": MIN_FREE_RAM_GB,
            },
            "message": msg,
        },
        status=503,
        headers={"Retry-After": "300"},
    )


def normalize_legacy_model_alias(body: bytes) -> tuple[bytes, bool]:
    """Rewrite retired public model IDs to the stable local-model alias."""
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body, False
    if not isinstance(payload, dict) or payload.get("model") not in LEGACY_MODEL_ALIASES:
        return body, False
    payload["model"] = QUEUE_MODEL_ALIAS
    return json.dumps(payload, separators=(",", ":")).encode("utf-8"), True


def per_model_queues_enabled() -> bool:
    return os.environ.get("GUARDIAN_PER_MODEL_QUEUES", "false").strip().lower() in {"true", "1", "yes"}


_WORKER_ROUTE_SEATS = {"aiwa-clerk": "clerk", "workbench-executor": "glm", "aiwa-consult": "consult"}


def queue_model_id(request: dict) -> str | None:
    """Which model's queue a stored job request belongs to (None if the registry cannot place it)."""
    try:
        registry = model_registry.load_registry()
    except model_registry.RegistryError:
        return None
    if is_worker_job(request):
        policy = worker_policies().get(str(request["_guardian_worker"].get("work_class")))
        seat = _WORKER_ROUTE_SEATS.get(policy.route if policy else "")
    elif fleet_router_enabled():
        model = request.get("model")
        seat = seat_for_model(model)
        if seat == "cloud":
            spec = registry.get(str(model))
            return spec.id if spec else None
    else:
        seat = "glm"  # fleet off forces every queued job onto the Workbench model
    spec = registry.for_seat(seat) if seat else None
    return spec.id if spec else None


def notify_queue(model_id: str | None) -> None:
    """Wake the worker for one model's queue (and the legacy single worker)."""
    guardian.queue_event.set()
    event = guardian.queue_events.get(model_id) if model_id else None
    if event is not None:
        event.set()


def _queue_authorized(request: web.Request) -> bool:
    """Queue control is local-only unless an explicit token is configured."""
    remote = request.remote or ""
    if remote in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}:
        return True
    if not QUEUE_ALLOW_REMOTE or not QUEUE_AUTH_TOKEN:
        return False
    authorization = request.headers.get("Authorization", "")
    supplied = authorization.removeprefix("Bearer ").strip()
    return bool(supplied) and hmac.compare_digest(supplied, QUEUE_AUTH_TOKEN)


def _queue_forbidden() -> web.Response:
    return web.json_response(
        {"error": {"message": "Queue endpoints require loopback or a configured bearer token.", "code": "queue_forbidden"}},
        status=403,
    )


async def _validate_queue_submission(request: web.Request) -> tuple[str, str, dict, dict]:
    """Validate and normalize a safe, non-streaming queued completion."""
    if request.content_length and request.content_length > QUEUE_MAX_REQUEST_BYTES:
        raise ValueError(f"Queue request exceeds {QUEUE_MAX_REQUEST_BYTES} bytes.")
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError) as exc:
        raise ValueError("Queue request body must be valid JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError("Queue request body must be a JSON object.")

    source = payload.get("source", "unknown")
    if not isinstance(source, str) or not source.strip() or len(source) > 80:
        raise ValueError("source must be a non-empty string of at most 80 characters.")
    idempotency_key = payload.get("idempotency_key") or request.headers.get("Idempotency-Key")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip() or len(idempotency_key) > 160:
        raise ValueError("idempotency_key is required and must be at most 160 characters.")

    decision_context = payload.get("decision_context")
    if not isinstance(decision_context, dict):
        raise ValueError("decision_context must be an object for Hermes to classify.")
    summary = decision_context.get("summary")
    if not isinstance(summary, str) or not summary.strip() or len(summary) > 12000:
        raise ValueError("decision_context.summary is required and must be at most 12000 characters.")

    completion = payload.get("request")
    if not isinstance(completion, dict) or not isinstance(completion.get("messages"), list) or not completion["messages"]:
        raise ValueError("request.messages must be a non-empty OpenAI-compatible message array.")
    if completion.get("stream") is True:
        raise ValueError("Queued jobs must use stream=false so their result can be durable and pollable.")
    if completion.get("tools") or completion.get("tool_choice"):
        raise ValueError("Queued jobs return a patch/result; model tools are not permitted.")
    if len(json.dumps(completion, separators=(",", ":")).encode("utf-8")) > QUEUE_MAX_REQUEST_BYTES:
        raise ValueError(f"Queued completion exceeds {QUEUE_MAX_REQUEST_BYTES} bytes.")

    # Fleet on: the model field is the caller's seat choice — never rewrite it
    # to a different GPU. Only fill in an omitted model from the fleet default
    # (serving id, same table as completions). Fleet off: keep the GLM-only force.
    completion = json.loads(json.dumps(completion))
    if fleet_router_enabled():
        model = completion.get("model")
        if not model or not str(model).strip():
            completion["model"] = fleet_router.SERVING_IDS[fleet_default_seat()]
    else:
        completion["model"] = QUEUE_MODEL_ALIAS
    completion["stream"] = False
    return idempotency_key.strip(), source.strip(), decision_context, completion


async def _consult_approval_for_submit(request: web.Request, idempotency_key: str) -> str:
    """Return a usable approval id for a consult job, or raise ApprovalError (needs_approval carries the record)."""
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        payload = {}
    approval_id = payload.get("approval_id") if isinstance(payload, dict) else None
    if not isinstance(approval_id, str) or not approval_id.strip():
        approval = guardian.approvals.create_pending(idempotency_key)
        raise ApprovalError("needs_approval", "Waiting for Carter's decision.", 409, approval)
    return guardian.approvals.check_usable(approval_id.strip(), idempotency_key)["id"]


async def queue_submit(request: web.Request) -> web.Response:
    """Enqueue a job on the seat its request.model names (fleet on).

    Hermes (HERMES_DECIDER_ENABLED, default off) may only wait-vs-reject for
    capacity and never fallback_cloud a local seat."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    try:
        idempotency_key, source, context, completion = await _validate_queue_submission(request)
    except ValueError as exc:
        return web.json_response({"error": {"message": str(exc), "code": "invalid_queue_job"}}, status=400)

    existing = guardian.job_store.get_by_idempotency_key(idempotency_key)
    if existing:
        return web.json_response({"idempotent": True, **existing.as_api()})

    # Gate the model the caller named: with FLEET_ROUTER off validation rewrites it to the local alias (so no cloud run),
    # but a refusal should not depend on that rewrite.
    raw = await request.json()
    named_cloud = _registry_cloud_spec((raw.get("request") or {}).get("model"))
    if named_cloud is not None:
        gated = cloud_gate_response(request, named_cloud)
        if gated is not None:
            return gated

    approval_id = None
    if fleet_router_enabled():
        # The code table owns the seat. Hermes (if enabled at all) only gets
        # wait-vs-reject for capacity.
        seat = seat_for_model(completion.get("model"))
        if seat == "cloud" and cloud_spec_for(completion.get("model")) is None:
            return guardian_error(
                f"Model '{completion.get('model')}' is not a local fleet seat; use cloud.",
                "route_cloud",
                409,
            )
        if seat == "consult" and qwen_approval_enabled():
            try:
                approval_id = await _consult_approval_for_submit(request, idempotency_key)
            except ApprovalError as exc:
                return qwen_session.approval_error_response(exc) if exc.code != "needs_approval" \
                    else qwen_session.needs_approval_response(exc.approval)
        elif seat == "consult":
            client = getattr(guardian, "_client", None)
            if client is None:
                return guardian_error("AIWA occupant unknown.", "aiwa_unreachable", 503)
            occupant, model_id, reachable = await fleet_router.occupant_cache.get(client)
            if not reachable or occupant in {None, "", "unknown"}:
                return guardian_error(
                    "AIWA is unreachable or occupant is unknown.",
                    "aiwa_unreachable",
                    503,
                )
            if occupant == "clerk":
                log.info("downgraded_consult=clerk on job submit; consult swap is gated")
                seat = "clerk"
                completion = dict(completion)
                completion["model"] = fleet_router.SERVING_IDS["clerk"]
            elif occupant != "consult":
                return fleet_router.aiwa_wrong_occupant_response(occupant, model_id, "consult")

        if not hermes_decider_enabled():
            decision = {
                "route": CANONICAL_LOCAL_ROUTE,
                "reason": "fleet seat from model table; hermes decider disabled",
                "priority": 50,
            }
        else:
            try:
                decision = await guardian.hermes_decider.decide(
                    context, guardian.job_store.summary()
                )
            except HermesDecisionError as exc:
                log.warning(f"Hermes declined to decide queue routing: {exc}")
                return web.json_response(
                    {"error": {"message": str(exc), "code": "hermes_decision_unavailable"}},
                    status=503,
                )
            except Exception as exc:  # fail closed on any decider failure
                log.warning(f"Hermes decider crashed: {exc}")
                return web.json_response(
                    {"error": {"message": str(exc), "code": "hermes_decision_unavailable"}},
                    status=503,
                )
            decision = admission_only(decision)
            guardian.job_store.log_decision(source, decision, context)
            if decision.get("route") not in {CANONICAL_LOCAL_ROUTE, "bypass"}:
                # Fail closed: admit or reject are the only verdicts Hermes may give.
                msg = "Hermes returned a verdict other than admit or reject."
                log.warning(msg)
                return web.json_response(
                    {"error": {"message": msg, "code": "hermes_decision_unavailable"}},
                    status=503,
                )
            if decision["route"] != CANONICAL_LOCAL_ROUTE:
                return web.json_response({"status": "not_queued", "decision": decision})
    else:
        try:
            decision = await guardian.hermes_decider.decide(
                context, guardian.job_store.summary()
            )
        except HermesDecisionError as exc:
            log.warning(f"Hermes declined to decide queue routing: {exc}")
            return web.json_response(
                {"error": {"message": str(exc), "code": "hermes_decision_unavailable"}}, status=503
            )
        decision = admission_only(decision)
        guardian.job_store.log_decision(source, decision, context)
        if decision.get("route") not in {CANONICAL_LOCAL_ROUTE, "bypass"}:
            msg = "Hermes returned a verdict other than admit or reject."
            log.warning(msg)
            return web.json_response(
                {"error": {"message": msg, "code": "hermes_decision_unavailable"}}, status=503
            )
        if decision["route"] != CANONICAL_LOCAL_ROUTE:
            return web.json_response({"status": "not_queued", "decision": decision})

    if approval_id:
        decision = {**decision, "approval_id": approval_id}
    job_model_id = queue_model_id(completion)
    job, created = guardian.job_store.submit(
        idempotency_key=idempotency_key,
        source=source,
        priority=decision["priority"],
        request=completion,
        decision=decision,
        model_id=job_model_id,
    )
    notify_queue(job_model_id)
    note_dispatch_path(request, "queue_job", source=source, model=completion.get("model"))
    log.info(f"queue accepted {job.job_id} from {source} at priority {job.priority}")
    return web.json_response(job.as_api(), status=202 if created else 200)


async def queue_status(request: web.Request) -> web.Response:
    if not _queue_authorized(request):
        return _queue_forbidden()
    job = guardian.job_store.get(request.match_info["job_id"])
    if not job:
        return web.json_response({"error": {"message": "Queue job not found.", "code": "queue_job_not_found"}}, status=404)
    return web.json_response(job.as_api())


async def queue_cancel(request: web.Request) -> web.Response:
    if not _queue_authorized(request):
        return _queue_forbidden()
    job = guardian.job_store.get(request.match_info["job_id"])
    if not job:
        return web.json_response({"error": {"message": "Queue job not found.", "code": "queue_job_not_found"}}, status=404)
    if job.status == "running" and is_worker_job(job.request):
        active = guardian.active_workers.get(job.job_id)
        if active is None:
            return web.json_response({"error": {"message": "Running worker is not cancellable at this moment.", "code": "worker_cancel_unavailable"}}, status=409)
        active["cancel"].set()
        # run_worker owns platform-correct process-tree termination; wait for
        # its task to observe the event and write the terminal state.
        for _ in range(100):
            current = guardian.job_store.get(job.job_id)
            if current and current.status == "cancelled":
                return web.json_response(current.as_api())
            await asyncio.sleep(0.05)
        return web.json_response({"error": {"message": "Worker cancellation timed out.", "code": "worker_cancel_timeout"}}, status=504)
    if job.status != "queued":
        return web.json_response(
            {"error": {"message": f"Only queued jobs can be cancelled (currently {job.status}).", "code": "queue_not_cancellable"}},
            status=409,
        )
    return web.json_response(guardian.job_store.cancel(job.job_id).as_api())


async def worker_profiles(request: web.Request) -> web.Response:
    """Expose only named worker capabilities, never raw model/provider choices."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    return web.json_response({"enabled": workers_enabled(), "profiles": profiles_as_api()})


async def worker_descriptor_v1(request: web.Request) -> web.Response:
    """Non-secret policy/cache projection; no probe, wake, admission or reservation."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    work_class = request.match_info["work_class"]
    if work_class not in {"mechanical_execution", "tool_execution"}:
        return web.json_response({"error": {"code": "invalid_worker_class"}}, status=400)
    # Copy existing cache fields without calling get(), which can refresh remotely.
    # No await between the policy/cache reads: one local event-loop snapshot.
    try:
        cache = fleet_router.occupant_cache
        payload = build_worker_descriptor(
            work_class, observed_at=int(time.time() * 1000), enabled=workers_enabled(),
            workbench_up=guardian._llama_up,
            aiwa_cache={"fetchedAt": cache._fetched_at, "reachable": cache.reachable, "modelId": cache.model_id},
        )
    except (AttributeError, ValueError, TypeError):
        return web.json_response({"error": {"code": "worker_descriptor_unavailable"}}, status=503)
    return web.json_response(payload)


async def worker_submit(request: web.Request) -> web.Response:
    """Admit a write-capable local worker into the guardian's durable queue."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    if not workers_enabled():
        return web.json_response(
            {"error": {"message": "Guardian local workers are disabled.", "code": "local_workers_disabled"}},
            status=503,
        )
    if request.content_length and request.content_length > QUEUE_MAX_REQUEST_BYTES:
        return web.json_response(
            {"error": {"message": f"Worker request exceeds {QUEUE_MAX_REQUEST_BYTES} bytes.", "code": "invalid_worker_job"}},
            status=400,
        )
    try:
        payload = await request.json()
        submitted = validate_worker_submission(payload)
    except (json.JSONDecodeError, ValueError) as exc:
        return web.json_response({"error": {"message": str(exc), "code": "invalid_worker_job"}}, status=400)

    admission = submitted.get("admission")
    if admission == "requires_cloud":
        return web.json_response({"error": {"message": "This quality floor requires cloud execution.", "code": "requires_cloud"}}, status=409)
    if admission == "gate_required":
        return web.json_response({"error": {"message": "Planning and deep analysis require an explicit operator or frontier gate.", "code": "consult_gate_required"}}, status=409)
    if admission == "consult_unavailable":
        return web.json_response({"error": {"message": "The gate is present, but consult is unavailable; no AIWA swap was attempted.", "code": "consult_unavailable"}}, status=503)

    existing = guardian.job_store.get_by_idempotency_key(submitted["idempotency_key"])
    if existing:
        return web.json_response({"idempotent": True, **existing.as_api()})

    spec = submitted["worker"]
    decision = {
        "route": "guardian_worker",
        "reason": f"guardian policy route for {spec['work_class']}",
        "priority": submitted["priority"],
    }
    guardian.job_store.log_decision(
        submitted["source"], decision,
        {"work_class": spec["work_class"], "route": decision["route"],
         "parent_run_id": spec["parent_run_id"], "workspace": spec["workspace"]},
    )
    worker_model_id = queue_model_id({"_guardian_worker": spec})
    job, created = guardian.job_store.submit(
        idempotency_key=submitted["idempotency_key"],
        source=submitted["source"],
        priority=submitted["priority"],
        request={"_guardian_worker": spec},
        decision=decision,
        model_id=worker_model_id,
    )
    notify_queue(worker_model_id)
    log.info("worker accepted %s from %s for %s", job.job_id, job.source, spec["work_class"])
    return web.json_response(job.as_api(), status=202 if created else 200)


def note_dispatch_path(request: web.Request, path: str, **fields) -> None:
    """Log one arrival with the caller's address and agent, so remaining bypassers can be named."""
    fields.update(remote=request.remote, agent=request.headers.get("User-Agent"))
    log.info(guardian.dispatch_paths.note(path, **fields))


def task_api_enabled() -> bool:
    return os.environ.get("GUARDIAN_TASK_API", "false").strip().lower() in {"true", "1", "yes"}


def cloud_dispatch_available() -> bool:
    return model_registry.cloud_flag_enabled()


# Tests replace this; production uses the real HTTPS transport.
CLOUD_TRANSPORT = cloud_backend.aiohttp_cloud_transport
_cloud_cache: dict = {}


def get_cloud_backend() -> "cloud_backend.CloudBackend":
    """One backend per process: it owns the concurrency counters and call window."""
    key = (QUEUE_DB_PATH, id(CLOUD_TRANSPORT))
    if key not in _cloud_cache:
        _cloud_cache.clear()
        _cloud_cache[key] = cloud_backend.CloudBackend(
            model_registry.load_registry(), cloud_backend.CloudSpendLedger.open(QUEUE_DB_PATH), transport=CLOUD_TRANSPORT
        )
    return _cloud_cache[key]


def cloud_spec_for(model) -> "model_registry.ModelSpec | None":
    """The registry's cloud model a request names, if cloud dispatch is on."""
    if not cloud_dispatch_available() or not model:
        return None
    try:
        spec = model_registry.load_registry().get(str(model).strip())
    except model_registry.RegistryError:
        return None
    return spec if spec and spec.locality == "cloud" else None


def _registry_cloud_spec(model) -> "model_registry.ModelSpec | None":
    if not model:
        return None
    try:
        spec = model_registry.load_registry().get(str(model).strip())
    except model_registry.RegistryError:
        return None
    return spec if spec and spec.locality == "cloud" else None


def cloud_refusal_response(exc: "cloud_backend.CloudRefused") -> web.Response:
    return guardian_error(exc.message, exc.code, exc.status)


def cloud_gate_response(request: web.Request, spec) -> web.Response | None:
    """Direct cloud naming skips the task API's clearance check, so it gets its own."""
    refused = cloud_gate.refusal(spec, _queue_authorized(request), request.headers.get(cloud_gate.CLEARANCE_HEADER))
    return guardian_error(refused[1], refused[0], refused[2]) if refused else None


async def handle_cloud_completion(request: web.Request, body: bytes, spec) -> web.Response:
    """Direct (non-queued) cloud call. Streaming is not offered; a busy model answers 429 instead of waiting."""
    gated = cloud_gate_response(request, spec)
    if gated is not None:
        return gated
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return guardian_error("Request body must be valid JSON.", "invalid_request", 400)
    if not isinstance(payload, dict):
        return guardian_error("Request body must be a JSON object.", "invalid_request", 400)
    if payload.get("stream") is True:
        return guardian_error("Cloud models do not stream through Guardian; send stream=false.", "cloud_stream_unsupported", 400)
    try:
        result = await get_cloud_backend().complete(spec, payload, wait=False)
    except cloud_backend.CloudRefused as exc:
        return cloud_refusal_response(exc)
    return web.json_response(result.body)


async def _run_cloud_job(job: QueueJob, spec) -> None:
    log.info(f"queue running {job.job_id} on cloud model {spec.id}")
    try:
        result = await get_cloud_backend().complete(spec, dict(job.request), wait=True)
    except cloud_backend.CloudRefused as exc:
        guardian.job_store.fail(job.job_id, f"{exc.code}: {exc.message}")
        return
    except Exception as exc:  # noqa: BLE001
        guardian.job_store.fail(job.job_id, f"Cloud queue job failed: {type(exc).__name__}")
        log.exception(f"cloud queue worker crashed while running {job.job_id}")
        return
    guardian.job_store.finish(job.job_id, {
        "upstream_status": 200, "response": result.body,
        "cloud": {"model": spec.id, "cost_microusd": result.cost_microusd,
                  "prompt_tokens": result.prompt_tokens, "completion_tokens": result.completion_tokens},
    })
    log.info(f"queue succeeded {job.job_id} (cloud {spec.id})")


_SEAT_ALIASES = {"glm": "local-llm", "clerk": SERVING_IDS["clerk"], "consult": SERVING_IDS["consult"]}


# Tests replace this; production uses the real HTTPS transport.
JEV_TRANSPORT = jev_selector.aiohttp_transport


_selector_cache: dict = {}


def _alert_jev_fallback(task, reason: str) -> None:
    """One durable event per fallback so Chief can relay it; the task's evidence carries the same reason."""
    guardian.alerts.emit("jev_fallback", task.task_id, {"reason": reason, "fallback": "rules", "clearance": task.clearance})
    log.warning("jev pick failed (%s); task %s falls back to the rules selector", reason, task.task_id)


def _selector():
    """One selector per process: the Jev ledger holds a SQLite connection that should not be reopened per request."""
    key = (jev_selector.selector_name(), jev_selector.fallback_mode(), QUEUE_DB_PATH, id(JEV_TRANSPORT))
    if key not in _selector_cache:
        selector = jev_selector.selector_for_env(QUEUE_DB_PATH, transport=JEV_TRANSPORT, on_fallback=_alert_jev_fallback)
        if isinstance(selector, jev_selector.UnavailableSelector) or not getattr(selector, "cacheable", True):
            return selector  # not cached: a locked database or a late-arriving key should recover without a restart
        _selector_cache.clear()
        _selector_cache[key] = selector
    return _selector_cache[key]


def build_task_dispatcher() -> task_dispatch.TaskDispatcher:
    def request_for(spec, task):
        return {
            "model": _SEAT_ALIASES.get(spec.seat or "", spec.id),
            "messages": task.messages, "stream": False, **task.params,
        }

    def enqueue(*, request, decision, priority, idempotency_key, model_id):
        return guardian.job_store.submit(
            idempotency_key=idempotency_key, source="task-api", priority=priority,
            request=request, decision=decision, model_id=model_id,
        )

    env = task_dispatch.DispatchEnv(
        registry=model_registry.load_registry,
        probe=build_readiness_probe,
        store=guardian.task_store,
        approvals=guardian.approvals,
        enqueue=enqueue,
        flags=lambda: {
            "qwen_approval": qwen_approval_enabled(),
            "fleet_router": fleet_router_enabled(),
            "cloud_dispatch": cloud_dispatch_available(),
        },
        request_for=request_for,
        notify=notify_queue,
    )
    return task_dispatch.TaskDispatcher(env, _selector())


def _task_api_off() -> web.Response:
    return guardian_error("The task API is disabled (GUARDIAN_TASK_API).", "task_api_disabled", 404)


async def task_submit(request: web.Request) -> web.Response:
    """Chief hands over a task with no model named; Guardian chooses, checks, and enqueues."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    if not task_api_enabled():
        return _task_api_off()
    if request.content_length and request.content_length > QUEUE_MAX_REQUEST_BYTES:
        return guardian_error(f"Task exceeds {QUEUE_MAX_REQUEST_BYTES} bytes.", "invalid_task", 400)
    try:
        spec = task_dispatch.parse_task(await request.json())
    except (json.JSONDecodeError, ValueError) as exc:  # TaskValidationError is a ValueError
        return guardian_error(str(exc), "invalid_task", 400)
    note_dispatch_path(request, "task_api", clearance=spec.clearance)
    try:
        outcome = await build_task_dispatcher().submit(spec)
    except model_registry.RegistryError as exc:
        return guardian_error(str(exc), "model_registry_invalid", 500)
    return web.json_response(outcome.body, status=outcome.http_status)


async def task_status(request: web.Request) -> web.Response:
    if not _queue_authorized(request):
        return _queue_forbidden()
    if not task_api_enabled():
        return _task_api_off()
    row = guardian.task_store.get(request.match_info["task_id"])
    if row is None:
        return guardian_error("No such task.", "task_not_found", 404)
    dispatcher = build_task_dispatcher()
    job = guardian.job_store.get(row["job_id"]) if row["job_id"] else None
    return web.json_response(dispatcher.view(row, job))


async def alerts_list(request: web.Request) -> web.Response:
    """Alert events for Chief to relay. Read-only; poll with ?after=<last id seen>."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    try:
        after = int(request.query.get("after", "0"))
    except ValueError:
        return guardian_error("after must be an integer.", "invalid_after", 400)
    return web.json_response({"alerts": guardian.alerts.list(after)})


async def approvals_list(request: web.Request) -> web.Response:
    if not _queue_authorized(request):
        return _queue_forbidden()
    status = request.query.get("status")
    if status and status not in ("pending", "approved", "denied", "used", "expired"):
        return guardian_error("status must be pending, approved, denied, used or expired.", "invalid_status", 400)
    return web.json_response({"approvals": guardian.approvals.list(status)})


def _approval_decider_authorized(request: web.Request) -> web.Response | None:
    """Deciding spends Carter's authority, so loopback alone is not enough: any local process could self-approve.

    Fails closed when no decider token is configured.
    """
    if not QWEN_APPROVAL_TOKEN:
        return guardian_error(
            "Approval decisions are disabled until GUARDIAN_QWEN_APPROVAL_TOKEN is set.",
            "approval_token_not_configured", 503,
        )
    supplied = request.headers.get("Authorization", "").removeprefix("Bearer ").strip()
    if not supplied or not hmac.compare_digest(supplied, QWEN_APPROVAL_TOKEN):
        return guardian_error("Approval decisions need the approval bearer token.", "approval_forbidden", 403)
    return None


async def approvals_decide(request: web.Request) -> web.Response:
    """Record Carter's decision. Chief relays it from Room, holding the approval token."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    denied = _approval_decider_authorized(request)
    if denied is not None:
        return denied
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        payload = None
    decision = payload.get("decision") if isinstance(payload, dict) else None
    decided_by = payload.get("decided_by") if isinstance(payload, dict) else None
    if decision not in ("approve", "deny") or not isinstance(decided_by, str) or not decided_by.strip() or len(decided_by) > 80:
        return guardian_error(
            "Body needs decision (approve|deny) and decided_by (1-80 characters).", "invalid_decision", 400
        )
    try:
        record = guardian.approvals.decide(request.match_info["approval_id"], decision == "approve", decided_by.strip())
    except ApprovalError as exc:
        return qwen_session.approval_error_response(exc)
    if task_api_enabled():
        await build_task_dispatcher().on_approval(record)
    return web.json_response(record)


async def guardian_swap(request: web.Request) -> web.Response:
    """PR6: manager-owned AIWA swap. Same loopback auth as the job queue."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError):
        return web.json_response(
            {"error": {"message": "Swap body must be valid JSON.", "code": "invalid_swap_target"}},
            status=400,
        )
    to = payload.get("to") if isinstance(payload, dict) else None
    if not isinstance(to, str):
        to = ""
    gate = payload.get("gate") if isinstance(payload, dict) else None
    if not isinstance(gate, str):
        gate = ""
    return await aiwa_swap.perform_swap(
        to.strip().lower(),
        getattr(guardian, "_client", None),
        gate=gate.strip().lower(),
    )


async def proxy_handler(request: web.Request) -> web.StreamResponse:
    """Forward a single request to llama, streaming the response back.

    Three things make this non-trivial:
      1. SSE streaming — llama emits tokens as they're generated. We must
         stream chunks back to the client immediately, not buffer the whole
         response. (aiohttp's StreamResponse + async iteration handles this.)
      2. Cold start — ONLY for real generation (POST .../chat/completions or
         .../completions). Metadata probes (/v1/models, /metrics) never start
         llama — MCC dashboard polls those every ~15s and must not wake GPU.
      3. Active-request accounting — we bump a counter so the idle reaper
         knows not to kill llama mid-generation.
      4. Fleet seats (clerk/consult) bypass GLM lock/idle; metadata GETs stay
         GLM-only and gate offline on the in-process `_llama_up` cache.
    """
    # Real work = POST that actually generates tokens. Everything else is
    # metadata (status panel, metrics scrapes, health).
    is_real_work = (
        request.method == "POST"
        and ("/chat/completions" in request.path or "/completions" in request.path)
    )

    prefetched_body: bytes | None = None

    if fleet_router_enabled():
        if is_v1_models_get(request):
            return await synthetic_v1_models_response(
                getattr(guardian, "_client", None),
                llama_up=bool(guardian._llama_up),
            )

        # Metadata stays GLM-only; skip live health probe, use `_llama_up` cache.
        if is_glm_metadata_get(request):
            if not guardian._llama_up:
                return llama_offline_response()
            return await _glm_proxy(
                request, is_real_work=False, body=None, check_llama_up=False
            )

        if is_real_work:
            prefetched_body = await request.read()
            model = extract_model_from_body(prefetched_body)
            note_dispatch_path(request, "direct_named" if model and str(model).strip() else "direct_default", model=model)
            default_seat = fleet_default_seat()
            if not model or not str(model).strip():
                log.info("defaulted_model=%s", default_seat)
            seat = seat_for_model(model, default_seat=default_seat)
            if seat == "cloud":
                cloud_spec = cloud_spec_for(model)
                if cloud_spec is not None:
                    return await handle_cloud_completion(request, prefetched_body, cloud_spec)
                return guardian_error(
                    f"Model '{model}' is not a local fleet seat; use cloud.",
                    "route_cloud",
                    409,
                )
            if seat in {"clerk", "consult"}:
                return await handle_aiwa_completion(
                    request,
                    body=prefetched_body,
                    seat=seat,
                    client=guardian._client,
                    guardian=guardian,
                )
            # seat == glm: fall through to existing GLM path with prefetched body.

    return await _glm_proxy(request, is_real_work=is_real_work, body=prefetched_body)


async def _glm_proxy(
    request: web.Request,
    *,
    is_real_work: bool,
    body: bytes | None,
    check_llama_up: bool = True,
) -> web.StreamResponse:
    """Existing GLM-only proxy path (locks, idle bump, length-retry, wake)."""
    # Served-model-of-record headers. seat_hdrs (no Served-Model) goes on
    # guardian error responses; served_hdrs (full trio) on proxied completions.
    seat_hdrs, request_id = served_headers("glm", None)
    # If llama is down: only generation may cold-start it. Probes get a clean
    # offline response so the dashboard shows offline without loading the GGUF.
    # Fleet metadata already consulted guardian._llama_up — skip the live probe.
    if check_llama_up and not await guardian.is_llama_up():
        if not is_real_work:
            # 503 so MCC getLlamaStatus → state offline (empty 200 list would look "online").
            return web.json_response(
                {
                    "error": {
                        "message": "The local model is asleep (idle). Send a chat to wake it.",
                        "type": "llama_offline",
                        "code": "llama_offline",
                    },
                    "message": "The local model is asleep (idle). Send a chat to wake it.",
                },
                status=503,
            )
        # Real work while cold: kick the load, return a friendly 503 immediately.
        # Holding the HTTP request for 30–60s of GGUF load usually just produces
        # client timeouts / ugly status codes. Agents/orchestrator/MCC retry once
        # (or the human resends) — by then the local model is ready.
        if not workbench_seat_url():
            allowed, available = ram_ok_for_cold_start("request")
            if not allowed:
                # Don't promise "warming" — nothing is loading. The same gate inside
                # ensure_llama_started() covers the pre-warm and queue paths.
                guardian.last_start_failure = "ram_low"
                resp = ram_low_response(available)
                resp.headers.update(seat_hdrs)
                return resp
        log.info("cold generation request — starting local model (async start + friendly 503)")
        asyncio.create_task(ensure_llama_started(reason="request"))
        resp = warming_response()
        resp.headers.update(seat_hdrs)
        return resp

    # Build the upstream request.
    upstream_url = f"{guardian.llama_target}{request.path_qs}"
    interactive_caller = interactive.is_interactive(request)
    # Strip hop-by-hop headers (and guardian interactive token if present).
    fwd_headers = {
        k: v
        for k, v in request.headers.items()
        if k.lower() not in HOP_BY_HOP
        and not ((interactive_caller or workbench_seat_url()) and k.lower() == "authorization")
    }
    fwd_headers.update(workbench_seat_headers())
    if body is None:
        body = await request.read()
    body, model_alias_normalized = normalize_legacy_model_alias(body)
    if model_alias_normalized:
        # The payload length changed, so aiohttp must calculate a fresh value.
        fwd_headers = {k: v for k, v in fwd_headers.items() if k.lower() != "content-length"}
        log.info("normalized retired model alias to %s", QUEUE_MODEL_ALIAS)

    # The model id actually sent upstream (post-normalization); the served-model
    # of record for the glm seat.
    served_model_id = extract_model_from_body(body) or SERVING_IDS["glm"]
    served_hdrs = dict(seat_hdrs)
    served_hdrs["X-Guardian-Served-Model"] = served_model_id

    # Length-retry applies only to non-streaming chat completions we can parse.
    req_json = None
    if is_real_work and "/chat/completions" in request.path:
        try:
            parsed = json.loads(body) if body else None
            if isinstance(parsed, dict) and parsed.get("stream") is not True:
                req_json = parsed
        except (json.JSONDecodeError, UnicodeDecodeError):
            pass

    async def forward_with_length_retry() -> web.StreamResponse:
        """Buffered (non-streaming) forward that retries reasoning-loop deaths.

        finish_reason=length on this model means the trajectory looped and
        will never finish — more tokens don't help, a different seed does.
        """
        guardian.active_requests += 1
        guardian.last_request_time = time.time()
        # aiohttp recomputes Content-Length from data; the original header
        # would be wrong for a reseeded (different-length) retry body.
        retry_headers = {k: v for k, v in fwd_headers.items() if k.lower() != "content-length"}
        try:
            timeout = ClientTimeout(total=None, sock_connect=10, sock_read=600)
            attempt_body = body
            status = 502
            raw = b""
            up_headers: dict = {}
            for attempt in range(1 + LENGTH_RETRY_MAX):
                async with guardian._client.request(
                    request.method, upstream_url, headers=retry_headers,
                    data=attempt_body, timeout=timeout,
                ) as up:
                    status = up.status
                    up_headers = dict(up.headers)
                    raw = await up.read()
                guardian.last_request_time = time.time()
                if status != 200 or attempt >= LENGTH_RETRY_MAX:
                    break
                try:
                    result = json.loads(raw)
                    finish = result["choices"][0].get("finish_reason")
                except (json.JSONDecodeError, KeyError, IndexError, TypeError):
                    break
                if finish != "length":
                    break
                nudged = dict(req_json)
                base_seed = nudged.get("seed") if isinstance(nudged.get("seed"), int) else 42
                nudged["seed"] = base_seed + 1000003 * (attempt + 1)
                attempt_body = json.dumps(nudged).encode()
                log.warning(
                    f"finish_reason=length (reasoning loop?) — "
                    f"retry {attempt + 1}/{LENGTH_RETRY_MAX} with seed {nudged['seed']}"
                )
            resp_headers = {
                k: v for k, v in up_headers.items()
                if k.lower() not in HOP_BY_HOP and k.lower() != "content-length"
            }
            resp_headers.update(served_hdrs)
            if status < 400:
                guardian.served.record("glm", served_model_id, request_id)
            return web.Response(status=status, body=raw, headers=resp_headers)
        except (ClientError, asyncio.TimeoutError) as e:
            guardian._llama_up = False
            log.warning(f"upstream error: {e}")
            err = str(e).lower()
            if any(x in err for x in ("connect", "refused", "closing", "reset", "timeout", "unreachable")):
                resp = warming_response(str(e)[:80])
                resp.headers.update(seat_hdrs)
                return resp
            resp = web.json_response(
                {
                    "error": {
                        "message": f"Local model upstream error: {e}",
                        "type": "upstream_error",
                        "code": "upstream_error",
                    },
                    "message": f"Local model upstream error: {e}",
                },
                status=502,
            )
            resp.headers.update(seat_hdrs)
            return resp
        finally:
            guardian.active_requests -= 1
            guardian.last_request_time = time.time()

    async def forward() -> web.StreamResponse:
        guardian.active_requests += 1
        if is_real_work:
            guardian.last_request_time = time.time()
        try:
            # Long timeout — llama generation can take minutes for long outputs.
            timeout = ClientTimeout(total=None, sock_connect=10, sock_read=600)
            async with guardian._client.request(
                request.method, upstream_url, headers=fwd_headers, data=body, timeout=timeout
            ) as upstream_resp:
                # Stream the response back chunk-by-chunk.
                resp = web.StreamResponse(
                    status=upstream_resp.status,
                    reason=upstream_resp.reason,
                )
                for k, v in upstream_resp.headers.items():
                    if k.lower() not in HOP_BY_HOP:
                        resp.headers[k] = v
                if is_real_work:
                    resp.headers.update(served_hdrs)
                await resp.prepare(request)

                async for chunk in upstream_resp.content.iter_any():
                    await resp.write(chunk)
                await resp.write_eof()
                if is_real_work and upstream_resp.status < 400:
                    guardian.served.record("glm", served_model_id, request_id)
                return resp
        except (ClientError, asyncio.TimeoutError) as e:
            guardian._llama_up = False
            log.warning(f"upstream error: {e}")
            # During cold start the port can flap / refuse briefly — sound human.
            err = str(e).lower()
            if any(x in err for x in ("connect", "refused", "closing", "reset", "timeout", "unreachable")):
                resp = warming_response(str(e)[:80])
                if is_real_work:
                    resp.headers.update(seat_hdrs)
                return resp
            resp = web.json_response(
                {
                    "error": {
                        "message": f"Local model upstream error: {e}",
                        "type": "upstream_error",
                        "code": "upstream_error",
                    },
                    "message": f"Local model upstream error: {e}",
                },
                status=502,
            )
            if is_real_work:
                resp.headers.update(seat_hdrs)
            return resp
        finally:
            guardian.active_requests -= 1
            if is_real_work:
                guardian.last_request_time = time.time()

    if is_real_work:
        priority = interactive.PRIORITY_INTERACTIVE if interactive_caller else interactive.PRIORITY_DEFAULT
        # A direct generation cannot bypass the one-slot queue and evict its
        # context. It waits here rather than competing with queued work.
        async with fleet_router.seat_slot("glm", priority=priority), guardian.generation_lock:
            if req_json is not None:
                return await forward_with_length_retry()
            return await forward()
    return await forward()


# ─────────────────────────────────────────────────────────────────────────────
#  HERMES-DECIDED LOCAL QUEUE
# ─────────────────────────────────────────────────────────────────────────────


async def _run_aiwa_queued_job(job: QueueJob, seat: str) -> None:
    """Run a clerk/consult job by proxying to AIWA (stream=false).

    Never touches ensure_llama_started, generation_lock or active_requests —
    those protect the single GLM slot only.
    """
    log.info(f"queue running {job.job_id} from {job.source} on AIWA seat {seat}")
    try:
        client = getattr(guardian, "_client", None)
        if client is None:
            guardian.job_store.fail(job.job_id, "AIWA client unavailable; retry after guardian restart.")
            return
        if qwen_approval_enabled():
            await _run_aiwa_job_with_approval(job, seat, client)
            return
        occupant, model_id, reachable = await fleet_router.occupant_cache.get(client)
        if not reachable or occupant in {None, "", "unknown"}:
            guardian.job_store.fail(job.job_id, "AIWA unreachable or occupant unknown; retry later.")
            return
        if occupant != seat:
            if seat == "consult" and occupant == "clerk":
                log.info("downgraded_consult=clerk on job run; consult swap is gated")
                seat = "clerk"
            else:
                guardian.job_store.fail(
                    job.job_id,
                    f"AIWA occupant is {occupant} ({model_id}); {seat} job requires an operator swap.",
                )
                return
        payload = dict(job.request)
        payload["model"] = fleet_router.SERVING_IDS[seat]
        payload["stream"] = False
        timeout = ClientTimeout(
            total=QUEUE_JOB_TIMEOUT_S + 15, sock_connect=10, sock_read=QUEUE_JOB_TIMEOUT_S
        )
        holder = _job_holder(job, seat)
        async with fleet_router.seat_slot(seat, holder=holder):
            if model_slots.slots_active():
                # A swap may have finished between the first check and getting the slot.
                occupant, model_id, reachable = await fleet_router.occupant_cache.get(client)
                if not reachable or occupant != seat:
                    guardian.job_store.fail(
                        job.job_id, f"AIWA occupant is {occupant} ({model_id}); {seat} job requires an operator swap."
                    )
                    return
            await _post_aiwa_job(job, client, payload, seat, timeout, holder=holder)
    except Exception as exc:
        guardian.job_store.fail(job.job_id, f"AIWA queue job failed: {exc}")
        log.exception(f"queue worker crashed while running {job.job_id} on AIWA")


async def _run_aiwa_job_with_approval(job: QueueJob, seat: str, client) -> None:
    """GUARDIAN_QWEN_APPROVAL on: Resting-model jobs wait for the slot then check; Qwen jobs run as an approved session."""
    payload = dict(job.request)
    payload["model"] = fleet_router.SERVING_IDS[seat]
    payload["stream"] = False
    timeout = ClientTimeout(total=QUEUE_JOB_TIMEOUT_S + 15, sock_connect=10, sock_read=QUEUE_JOB_TIMEOUT_S)
    if seat == "consult":
        approval_id = (job.decision or {}).get("approval_id")
        try:
            await qwen_session.run_approved_qwen(
                approvals=guardian.approvals, approval_id=approval_id, task_id=(job.decision or {}).get("task_id") or job.idempotency_key, client=client,
                run=lambda: _post_aiwa_job(job, client, payload, seat, timeout),
            )
        except ApprovalError as exc:
            guardian.job_store.fail(job.job_id, f"{exc.code}: {exc.message}")
        except qwen_session.SessionError as exc:
            guardian.job_store.fail(job.job_id, f"{exc.code}: {exc.message}")
        return
    holder = _job_holder(job, seat)
    async with fleet_router.seat_slot(seat, holder=holder):
        occupant, model_id, reachable = await fleet_router.occupant_cache.get(client)
        if not reachable or occupant != seat:
            guardian.job_store.fail(
                job.job_id, f"AIWA occupant is {occupant} ({model_id}); {seat} job cannot run there now."
            )
            return
        await _post_aiwa_job(job, client, payload, seat, timeout, holder=holder)


def _job_holder(job: QueueJob, seat: str) -> model_slots.Holder | None:
    """Makes a clerk job preemptible by interactive chat. Consult-seat work and slots-off jobs never are."""
    if not model_slots.slots_active():
        return None
    return model_slots.Holder("job", job.job_id, seat, preemptible=seat != "consult")


async def _post_aiwa_job(
    job: QueueJob, client, payload: dict, seat: str, timeout: ClientTimeout, holder: model_slots.Holder | None = None
) -> None:
    """Send one AIWA job. The caller holds the seat slot.

    If interactive chat takes the slot over (holder.preempted), the upstream call is cancelled and the job
    goes back to queued without costing an attempt; the worker loop runs it again.
    """
    guardian.last_aiwa_activity = time.time()
    if seat == "consult":
        guardian.last_aiwa_consult_activity = time.time()
    _, preempted = await model_slots.run_preemptible(_post_aiwa_job_upstream(job, client, payload, seat, timeout), holder)
    if preempted:
        guardian.job_store.requeue(job.job_id)
        log.info(f"queue requeued {job.job_id} (aiwa {seat}): preempted by interactive chat")


async def _post_aiwa_job_upstream(job: QueueJob, client, payload: dict, seat: str, timeout: ClientTimeout) -> None:
    async with client.post(
        f"{fleet_router.aiwa_base()}/v1/chat/completions", json=payload, timeout=timeout
    ) as upstream_resp:
        body = await upstream_resp.read()
        if len(body) > QUEUE_MAX_RESULT_BYTES:
            guardian.job_store.fail(
                job.job_id,
                f"Local-model result exceeded durable queue limit of {QUEUE_MAX_RESULT_BYTES} bytes.",
            )
            return
        text = body.decode(errors="replace")
        if upstream_resp.status >= 400:
            guardian.job_store.fail(job.job_id, f"AIWA returned HTTP {upstream_resp.status}: {text[:1200]}")
            return
        try:
            result = json.loads(text)
        except json.JSONDecodeError:
            result = {"text": text}
        guardian.job_store.finish(
            job.job_id, {"upstream_status": upstream_resp.status, "response": result}
        )
        log.info(f"queue succeeded {job.job_id} (aiwa {seat})")


async def run_queued_job(job: QueueJob) -> None:
    """Run one durable job while holding the same one-slot generation lock."""
    if is_worker_job(job.request):
        cancel_event = asyncio.Event()
        active = {"cancel": cancel_event, "process": None}
        guardian.active_workers[job.job_id] = active
        try:
            def remember_process(proc):
                active["process"] = proc
                if proc is not None:
                    guardian.job_store.set_worker_pid(job.job_id, proc.pid)

            result = await run_worker(
                job.request["_guardian_worker"], cancel_event=cancel_event,
                on_process=remember_process,
            )
            guardian.job_store.finish(job.job_id, result)
            log.info("guardian worker succeeded %s", job.job_id)
        except WorkerCancelled as exc:
            guardian.job_store.cancel_running(job.job_id, str(exc))
            log.info("guardian worker cancelled %s", job.job_id)
        except Exception as exc:
            guardian.job_store.fail(job.job_id, f"Guardian worker failed: {exc}")
            log.exception("guardian worker crashed %s", job.job_id)
        finally:
            guardian.active_workers.pop(job.job_id, None)
        return
    named = job.request.get("model")
    cloud_named = _registry_cloud_spec(named)
    if cloud_named is not None:
        # Never fall through to the GLM path with a cloud model name.
        if cloud_dispatch_available():
            await _run_cloud_job(job, cloud_named)
        else:
            guardian.job_store.fail(job.job_id, "cloud_disabled: Cloud dispatch is disabled (GUARDIAN_CLOUD).")
        return
    if fleet_router_enabled() and seat_for_model(job.request.get("model")) in {"clerk", "consult"}:
        await _run_aiwa_queued_job(
            job, seat_for_model(job.request.get("model"))
        )
        return
    log.info(f"queue running {job.job_id} from {job.source}")
    try:
        async with fleet_router.seat_slot("glm"), guardian.generation_lock:
            if not await ensure_llama_started(reason=f"queue:{job.job_id}"):
                guardian.job_store.fail(job.job_id, start_failure_message())
                return

            guardian.active_requests += 1
            guardian.last_request_time = time.time()
            try:
                timeout = ClientTimeout(
                    total=QUEUE_JOB_TIMEOUT_S + 15, sock_connect=10, sock_read=QUEUE_JOB_TIMEOUT_S
                )
                async with guardian._client.post(
                    f"{guardian.llama_target}/v1/chat/completions",
                    json=job.request,
                    headers=workbench_seat_headers(),
                    timeout=timeout,
                ) as upstream_resp:
                    body = await upstream_resp.read()
                    if len(body) > QUEUE_MAX_RESULT_BYTES:
                        guardian.job_store.fail(
                            job.job_id,
                            f"Local-model result exceeded durable queue limit of {QUEUE_MAX_RESULT_BYTES} bytes.",
                        )
                        return
                    text = body.decode(errors="replace")
                    if upstream_resp.status >= 400:
                        guardian.job_store.fail(job.job_id, f"Local model returned HTTP {upstream_resp.status}: {text[:1200]}")
                        return
                    try:
                        result = json.loads(text)
                    except json.JSONDecodeError:
                        result = {"text": text}
                    guardian.job_store.finish(
                        job.job_id,
                        {"upstream_status": upstream_resp.status, "response": result},
                    )
                    log.info(f"queue succeeded {job.job_id}")
            except (ClientError, asyncio.TimeoutError) as exc:
                guardian._llama_up = False
                guardian.job_store.fail(job.job_id, f"Local-model request failed: {exc}")
                log.warning(f"queue failed {job.job_id}: {exc}")
            finally:
                guardian.active_requests -= 1
                guardian.last_request_time = time.time()
    except Exception as exc:
        # Never leave a claimed job in running state due to a guardian bug.
        guardian.job_store.fail(job.job_id, f"Guardian queue worker failed: {exc}")
        log.exception(f"queue worker crashed while running {job.job_id}")


async def _queue_loop(model_id: str | None) -> None:
    """Claim and run jobs one at a time. model_id None is the legacy single global queue."""
    event = guardian.queue_event if model_id is None else guardian.queue_events.setdefault(model_id, asyncio.Event())
    while True:
        if model_id and model_slots.slots_active():
            # A swap holds this model's host: leave jobs queued instead of claiming them into a stall.
            await model_slots.get_slots().wait_available(model_id)
        job = guardian.job_store.claim_next(model_id)
        if job:
            await run_queued_job(job)
            continue

        event.clear()
        # Prevent a submit between claim_next() and clear() from being
        # missed and waiting for the next polling timeout.
        if guardian.job_store.has_queued_work(model_id):
            continue
        try:
            await asyncio.wait_for(event.wait(), timeout=30)
        except asyncio.TimeoutError:
            pass


def _local_queue_model_ids() -> list[str] | None:
    """Models that get their own worker, or None when the registry cannot be read."""
    try:
        return [s.id for s in model_registry.load_registry() if s.locality == "local"]
    except model_registry.RegistryError as exc:
        log.error(f"per-model queues disabled, registry unreadable: {exc}")
        return None


def _cloud_queue_workers() -> dict[str, int]:
    try:
        registry = model_registry.load_registry()
    except model_registry.RegistryError:
        return {}
    return {s.id: cloud_backend.CloudBackend._limit_for(s) for s in registry if s.locality == "cloud"}


async def queue_worker(app: web.Application) -> None:
    """Claim queued work in priority/FIFO order and retain it across restarts."""
    recovered = guardian.job_store.recover_interrupted()
    if recovered:
        log.warning(f"queue requeued {recovered} interrupted job(s) after guardian restart")
    model_ids = _local_queue_model_ids() if per_model_queues_enabled() else None
    if model_ids:
        placed = guardian.job_store.backfill_model_ids(queue_model_id)
        if placed:
            log.info(f"queue assigned {placed} pre-migration job(s) to a model queue")
        log.info(f"per-model queue workers started: {', '.join(model_ids)}")
        loops = [asyncio.create_task(_queue_loop(mid)) for mid in model_ids]
        # One loop per allowed concurrent call, so a cloud model works its queue in parallel up to max_concurrent.
        for mid, count in (_cloud_queue_workers() if cloud_dispatch_available() else {}).items():
            log.info(f"cloud queue workers started: {mid} x{count}")
            loops += [asyncio.create_task(_queue_loop(mid)) for _ in range(count)]
        try:
            await asyncio.gather(*loops)
        except asyncio.CancelledError:
            log.info("per-model queue workers cancelled")
            for task in loops:
                task.cancel()
            await asyncio.gather(*loops, return_exceptions=True)
            raise
        return
    log.info("Hermes-decided local queue worker started")
    try:
        await _queue_loop(None)
    except asyncio.CancelledError:
        log.info("Hermes-decided local queue worker cancelled")
        raise


async def guardian_queues(request: web.Request) -> web.Response:
    """Read-only per-model queue depth, running job and oldest wait."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    stats = guardian.job_store.queue_stats()
    try:
        ids = model_registry.load_registry().ids()
    except model_registry.RegistryError:
        ids = []
    empty = {"queued": 0, "running": 0, "running_job_id": None, "oldest_wait_s": None}
    queues = {mid: stats.pop(mid, dict(empty)) for mid in ids}
    queues.update(stats)  # e.g. 'unassigned' rows the registry cannot place
    return web.json_response({"per_model_queues": per_model_queues_enabled(), "queues": queues})


async def guardian_sleep(request: web.Request) -> web.Response:
    """Stop an idle local model cleanly after a verification run or manual drain."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    summary = guardian.job_store.summary()
    if guardian.active_requests or summary["queued"] or summary["running"]:
        return web.json_response(
            {
                "error": {
                    "message": "The local model cannot sleep while a generation or queue job is active.",
                    "code": "queue_not_idle",
                }
            },
            status=409,
        )

    async with guardian.generation_lock:
        async with guardian.start_lock:
            if guardian.active_requests:
                return web.json_response(
                    {"error": {"message": "The local model became active while draining.", "code": "queue_not_idle"}},
                    status=409,
                )
            if not await guardian.is_llama_up():
                return web.json_response({"status": "already_asleep", "llama_up": False})
            stopped, detail = await pm2("stop")
            if not stopped:
                return web.json_response(
                    {"error": {"message": f"PM2 could not stop the local model: {detail[:600]}", "code": "pm2_stop_failed"}},
                    status=502,
                )
            guardian._llama_up = False
            guardian.last_request_time = time.time()
            log.info("Local model put to sleep by guardian control request")
            return web.json_response({"status": "asleep", "llama_up": False})


# ─────────────────────────────────────────────────────────────────────────────
#  BACKGROUND TASK: PRE-WARM ON SERVICE STARTUP
# ─────────────────────────────────────────────────────────────────────────────


async def _port_open(host: str, port: int) -> bool:
    """True if something is listening on host:port."""
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=1.0
        )
        writer.close()
        await writer.wait_closed()
        return True
    except (OSError, asyncio.TimeoutError):
        return False


async def prewarm_watcher(app: web.Application) -> None:
    """Watch the MCC port. On down→up transition, pre-warm llama."""
    if workbench_seat_url() or os.environ.get("GUARDIAN_DISABLE_PREWARM", "").strip().lower() in {"1", "true", "yes"}:
        log.info("prewarm watcher disabled (remote workbench seat mode)")
        return
    # Track the last-seen state of each watched port so we only fire on
    # the down→up EDGE, not every poll while it stays up.
    last_state: dict[int, bool] = {p: False for p in PREWARM_PORTS}

    log.info(f"prewarm watcher started — watching ports {PREWARM_PORTS}")
    try:
        while True:
            for port in PREWARM_PORTS:
                up_now = await _port_open("127.0.0.1", port)
                was_up = last_state[port]
                if up_now and not was_up:
                    log.info(f"port {port} came up — pre-warming llama")
                    # Fire-and-forget: don't block the watcher on llama startup.
                    # ensure_llama_started is idempotent + deduped.
                    asyncio.create_task(ensure_llama_started(reason=f"prewarm:{port}"))
                last_state[port] = up_now
            await asyncio.sleep(PREWARM_POLL_S)
    except asyncio.CancelledError:
        log.info("prewarm watcher cancelled")
        raise


# ─────────────────────────────────────────────────────────────────────────────
#  BACKGROUND TASK: SLOT ACTIVITY POLLER
# ─────────────────────────────────────────────────────────────────────────────


async def slot_activity_poller(app: web.Application) -> None:
    """Poll llama /slots to detect direct activity (bypassing the proxy).

    When pi or any other tool hits 8081 directly, the guardian's proxy handler
    never fires — so last_request_time never updates and the idle reaper kills
    llama mid-generation. This task polls the slots endpoint every few seconds;
    if any slot is actively processing, it bumps last_request_time.
    """
    poll_s = 5  # check every 5s — slots status is near-instant
    log.info("slot activity poller started")
    try:
        while True:
            await asyncio.sleep(poll_s)
            if not await guardian.is_llama_up():
                continue
            try:
                async with guardian._client.get(
                    f"{guardian.llama_target}/slots",
                    headers=workbench_seat_headers(),
                    timeout=aiohttp.ClientTimeout(total=3),
                ) as resp:
                    if resp.status == 200:
                        slots = await resp.json()
                        for s in slots:
                            if s.get("is_processing"):
                                guardian.last_request_time = time.time()
                                break
            except Exception:
                pass  # transient — slot poll failing shouldn't crash the guardian
    except asyncio.CancelledError:
        log.info("slot activity poller cancelled")
        raise


# ─────────────────────────────────────────────────────────────────────────────
#  BACKGROUND TASK: SINGLE LLAMA ENFORCER
# ─────────────────────────────────────────────────────────────────────────────


async def enforce_single_llama(app: web.Application) -> None:
    """Ensure only ONE llama-server process exists at any time.

    Runs on startup to kill strays, then polls periodically. PM2 is the
    source of truth for which llama-server.exe is authoritative:
      - PM2 online → keep the PM2-tracked PID, kill every other
      - PM2 stopped → every running llama-server.exe is an orphan
      - PM2 unknown/errored → make no destructive change until PM2 is observable

    Why: an orphan llama-server holding port 8081 will refuse PM2's fresh
    spawns' bind attempts. The old logic "keep whoever holds :8081" made
    the orphan authoritative and killed the healthy PM2 process, which
    PM2 then autorestarted — 30 s later the enforcer killed it again. The
    crash-loop stopped only on manual intervention. PM2 as source of
    truth breaks that feedback loop.
    """
    if workbench_seat_url():
        log.info("single-llama enforcer disabled on AIWA (delegated to remote workbench-seat daemon)")
        return
    import subprocess

    # Run once at startup immediately, then poll every 30s.
    FIRST_RUN = True
    POLL_S = 30
    RECOVERY_COOLDOWN_S = 300  # 5 min — prevent enforcer kill loops
    log.info("single-llama enforcer started")

    async def _enforce():
        nonlocal FIRST_RUN
        try:
            pids = _llama_pids()

            if not pids:
                if FIRST_RUN:
                    log.info("enforcer: no llama processes found on startup")
                FIRST_RUN = False
                return

            pm2_status, pm2_pid = _pm2_get_llama_pid()

            if pm2_status == "online" and pm2_pid > 0:
                if pm2_pid in pids:
                    keep_pid = pm2_pid
                else:
                    # Transient race: PM2 says online but its PID isn't in the
                    # tasklist snapshot yet. Skip this tick — resolves on the next.
                    log.debug(
                        f"enforcer: pm2 pid {pm2_pid} not in tasklist yet, skipping"
                    )
                    FIRST_RUN = False
                    return
            elif pm2_status == "stopped":
                keep_pid = None  # every running llama-server.exe is an orphan
            else:
                # A failed PM2 query must never make the enforcer kill a
                # possibly healthy server. Wait for PM2 to become observable.
                log.warning(
                    f"enforcer: PM2 state is {pm2_status}; leaving llama PIDs alone"
                )
                FIRST_RUN = False
                return

            listener_pid = _llama_listener_pid()
            if (
                pm2_status == "online"
                and keep_pid is not None
                and listener_pid is not None
                and listener_pid != keep_pid
            ):
                # A stale process owns :8081 while PM2 is trying to replace it.
                # BUT: transient PID mismatches during model load (child
                # processes, MTP draft contexts) are normal and must NOT
                # trigger recovery. Only recover if the model is actually
                # broken AND we haven't recovered recently.
                elapsed = time.time() - guardian.last_enforcer_recovery
                if elapsed < RECOVERY_COOLDOWN_S:
                    log.info(
                        f"enforcer: port {LLAMA_PORT} PID mismatch "
                        f"(listener={listener_pid}, pm2={keep_pid}) "
                        f"but recovery cooldown active ({elapsed:.0f}s ago); skipping"
                    )
                    FIRST_RUN = False
                    return

                # Check if the model is actually serving. If it responds to
                # health checks, the PID mismatch is cosmetic — don't kill a
                # working server over a pidof artifact.
                listener_alive = False
                import aiohttp as _ah
                try:
                    async with guardian._client.get(
                        f"http://127.0.0.1:{LLAMA_PORT}/v1/health",
                        timeout=_ah.ClientTimeout(total=2.0),
                    ) as _resp:
                        listener_alive = _resp.status == 200
                except Exception:
                    pass

                if listener_alive:
                    log.info(
                        f"enforcer: port {LLAMA_PORT} PID mismatch "
                        f"(listener={listener_pid}, pm2={keep_pid}) "
                        f"but /v1/health is 200 — model is serving; skipping recovery"
                    )
                    FIRST_RUN = False
                    return

                # Model is NOT responding AND there's a stale PID. Recover.
                log.warning(
                    f"enforcer: port {LLAMA_PORT} is owned by stale PID {listener_pid} "
                    f"and /v1/health is NOT 200; recovering PM2 PID {keep_pid}"
                )
                async with guardian.start_lock:
                    await pm2("stop")
                    for stale_pid in _llama_pids():
                        subprocess.run(
                            ["taskkill", "/F", "/PID", str(stale_pid)],
                            capture_output=True, timeout=10,
                            creationflags=subprocess.CREATE_NO_WINDOW,
                        )
                    for _ in range(20):
                        if not _llama_pids():
                            break
                        await asyncio.sleep(1)
                    if _llama_pids():
                        log.error("enforcer: stale llama process survived recovery; not restarting")
                        FIRST_RUN = False
                        return
                    await _gpu_cooldown("enforcer recovery")
                    await pm2("start")
                guardian.last_enforcer_recovery = time.time()
                FIRST_RUN = False
                return

            killed = 0
            for pid in pids:
                if pid != keep_pid:
                    log.warning(
                        f"enforcer: killing orphan llama PID {pid} "
                        f"(pm2 status={pm2_status}, pm2 pid={pm2_pid}, keep={keep_pid})"
                    )
                    subprocess.run(
                        ["taskkill", "/F", "/PID", str(pid)],
                        capture_output=True, timeout=10,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    killed += 1

            if FIRST_RUN:
                if keep_pid and killed == 0:
                    log.info(
                        f"enforcer: 1 llama process found (PID {keep_pid}, "
                        f"pm2 status={pm2_status})"
                    )
                elif killed:
                    log.info(f"enforcer: reaped {killed} orphan(s) on startup")
            FIRST_RUN = False
        except Exception as e:
            log.warning(f"enforcer check failed: {e}")

    try:
        while True:
            await _enforce()
            await asyncio.sleep(POLL_S)
    except asyncio.CancelledError:
        log.info("single-llama enforcer cancelled")
        raise


# ─────────────────────────────────────────────────────────────────────────────
#  BACKGROUND TASK: IDLE REAPER
# ─────────────────────────────────────────────────────────────────────────────


async def idle_reaper(app: web.Application) -> None:
    """Stop llama after IDLE_TIMEOUT_MIN of no activity.

    Activity is tracked three ways:
      1. Proxy traffic (requests through guardian on port 8080)
      2. Slot polling (direct usage on 8081 from pi or other tools)
      3. Active request count (mid-generation protection)

    Never fires while active_requests > 0.
    """
    timeout_s = IDLE_TIMEOUT_MIN * 60
    log.info(f"idle reaper started — timeout {IDLE_TIMEOUT_MIN} min")
    try:
        while True:
            await asyncio.sleep(IDLE_POLL_S)
            if guardian.active_requests > 0:
                continue  # something is in flight — leave it alone
            if not await guardian.is_llama_up():
                continue  # already stopped — nothing to do
            idle_for = time.time() - guardian.last_request_time
            if idle_for >= timeout_s:
                log.info(
                    f"llama idle for {idle_for/60:.1f} min — stopping "
                    f"(threshold {IDLE_TIMEOUT_MIN} min)"
                )
                await pm2("stop")
                guardian._llama_up = False
                # Reset last_request_time so we don't immediately re-fire.
                guardian.last_request_time = time.time()
    except asyncio.CancelledError:
        log.info("idle reaper cancelled")
        raise


# ─────────────────────────────────────────────────────────────────────────────
#  BACKGROUND TASK: CONSULT IDLE RESTORER (AIWA-only)
# ─────────────────────────────────────────────────────────────────────────────


async def consult_idle_restorer(app: web.Application) -> None:
    """Swap AIWA back to clerk after CONSULT_IDLE_RESTORE_S of consult idle.

    TTL 0/unset = task runs but never restores (merge default). Uses the same
    in-process perform_swap path as POST /__guardian/swap — never a loopback
    HTTP call. Never touches GLM locks or activity clocks.
    """
    ttl = CONSULT_IDLE_RESTORE_S
    log.info(f"consult idle restorer started — TTL {ttl} s")
    try:
        while True:
            await asyncio.sleep(IDLE_POLL_S)
            if ttl <= 0 or qwen_approval_enabled():
                continue  # with approvals on, the session reloads the resting model itself
            client = getattr(guardian, "_client", None)
            if client is None:
                continue
            if aiwa_swap.swap_slot.busy:
                log.info("consult restore skipped: swap already in flight")
                continue
            if guardian.job_store.summary().get("running", 0):
                continue  # a clerk/consult job holds occupancy
            occupant, model_id, reachable = await fleet_router.occupant_cache.get(client)
            if not reachable or occupant != "consult":
                continue  # already clerk, unknown, or unreachable
            if guardian.last_aiwa_consult_activity <= 0.0:
                guardian.last_aiwa_consult_activity = time.time()  # unknown clock — start counting now
                continue
            idle_for = time.time() - guardian.last_aiwa_consult_activity
            if idle_for < ttl:
                continue
            log.info(
                f"consult idle for {idle_for/60:.1f} min — restoring clerk "
                f"(threshold {ttl/60:.1f} min)"
            )
            resp = await aiwa_swap.perform_swap("clerk", client)
            status = getattr(resp, "status", None)
            if status == 200:
                log.info("consult idle restore: clerk restored")
            else:
                body = ""
                if hasattr(resp, "text"):
                    try:
                        body = (await resp.text())[:200]
                    except Exception:
                        pass
                # Expected while FLEET_SWAP_OWNER=false (409 swap_board_owns_ssh):
                # swallow, retry on the next poll. Never crash the task.
                log.warning(f"consult idle restore refused ({status}): {body}")
            guardian.last_aiwa_consult_activity = time.time()  # don't re-fire immediately
    except asyncio.CancelledError:
        log.info("consult idle restorer cancelled")
        raise


# ─────────────────────────────────────────────────────────────────────────────
#  HEALTH ENDPOINT (for the guardian itself, not llama)
# ─────────────────────────────────────────────────────────────────────────────


async def guardian_health(request: web.Request) -> web.Response:
    """Lightweight liveness probe for the guardian process itself.

    PM2 / homelab-agent can hit this to confirm the proxy is alive without
    caring whether llama is currently up. (Llama's health is at /v1/models,
    which proxies through.)

    Unlike /__guardian/seats (cache-only), this probe MAY live-GET llama
    /v1/health and writes the result into guardian._llama_up so the next
    cache-only reader (seats, /v1/models) sees current truth. The seats
    snapshot is embedded under "seats" for one-request fleet status; no
    queue auth so the public liveness use case keeps working.
    """
    llama_up = await guardian.is_llama_up()
    guardian._llama_up = bool(llama_up)
    client = getattr(guardian, "_client", None)
    if client is not None:
        occupant, model_id, reachable = await fleet_router.occupant_cache.get(client)
    else:
        occupant, model_id, reachable = "unknown", None, False
    served = guardian.served.snapshot()
    return web.json_response(
        {
            "status": "ok",
            "llama_up": llama_up,
            "swap_owner": aiwa_swap.swap_owner_enabled(),
            "active_requests": guardian.active_requests,
            "queue": guardian.job_store.summary(),
            "idle_seconds": int(time.time() - guardian.last_request_time),
            "ram": ram_snapshot(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "seats": seats_snapshot(
                occupant=occupant,
                model_id=model_id,
                reachable=reachable,
                llama_up=llama_up,
                llama_target=guardian.llama_target,
            ),
            "served": served["served"],
            "served_total": served["served_total"],
            "turn_on_gaps": guardian_env.turn_on_gaps(),
            "interactive": interactive.health(),
            **qwen_session.health(),
        }
    )


async def guardian_seats(request: web.Request) -> web.Response:
    """Fleet seats snapshot (aiwa + workbench) — read-only, never wakes llama.

    Served regardless of FLEET_ROUTER (guardian control route). Workbench
    state is the in-process `_llama_up` cache only — NEVER is_llama_up(),
    which live-GETs 8081 /v1/health. The AIWA occupant comes from the shared
    PR1 OccupantCache (GET AIWA /v1/models, TTL'd), resolved through the
    fleet_router module so tests can swap the singleton. Auth matches the
    queue endpoints (loopback or configured bearer).
    """
    if not _queue_authorized(request):
        return _queue_forbidden()
    client = getattr(guardian, "_client", None)
    if client is not None:
        occupant, model_id, reachable = await fleet_router.occupant_cache.get(client)
    else:
        occupant, model_id, reachable = "unknown", None, False
    payload = seats_snapshot(
        occupant=occupant,
        model_id=model_id,
        reachable=reachable,
        llama_up=bool(guardian._llama_up),
        llama_target=guardian.llama_target,
    )
    payload["swap_owner"] = aiwa_swap.swap_owner_enabled()
    payload.update(guardian.served.snapshot())
    return web.json_response(payload)


def build_readiness_probe() -> model_registry.ReadinessProbe:
    """Wire registry readiness to in-process state. Never calls llama on 8081 (that wakes it)."""

    def workbench() -> model_registry.WorkbenchState:
        return model_registry.WorkbenchState(
            llama_up=bool(guardian._llama_up),
            ram_ok=bool(ram_snapshot()["cold_start_allowed"]),
            cooldown_remaining_s=STOP_START_COOLDOWN_S - (time.time() - guardian.last_stop_time),
            last_start_failure=guardian.last_start_failure,
        )

    async def aiwa() -> tuple[str, str | None, bool]:
        client = getattr(guardian, "_client", None)
        if client is None:
            return "unknown", None, False
        return await fleet_router.occupant_cache.get(client)

    def cloud(spec: model_registry.ModelSpec) -> model_registry.CloudState:
        if not cloud_dispatch_available():
            return model_registry.env_cloud_state(spec)
        return get_cloud_backend().state(spec)

    return model_registry.ReadinessProbe(workbench, aiwa, cloud)


async def guardian_models(request: web.Request) -> web.Response:
    """Read-only registry + live readiness. Same auth as the other control routes."""
    if not _queue_authorized(request):
        return _queue_forbidden()
    try:
        registry = model_registry.load_registry()
    except model_registry.RegistryError as exc:
        return guardian_error(str(exc), "model_registry_invalid", 500)
    models = await build_readiness_probe().snapshot(registry)
    return web.json_response({"models": models, "timestamp": datetime.now(timezone.utc).isoformat()})


# ─────────────────────────────────────────────────────────────────────────────
#  LISTENER WATCHDOG  (keeps port 8080 alive)
# ─────────────────────────────────────────────────────────────────────────────


def install_accept_failure_handler(
    loop: asyncio.AbstractEventLoop, suspect: asyncio.Event
) -> None:
    """Wake the watchdog the moment asyncio kills the listening socket.

    asyncio reports the fatal accept error through the loop exception handler
    rather than raising it anywhere we can catch, so this is the only hook that
    fires at the instant 8080 dies. Without it we'd wait up to a poll interval
    to notice. Everything else is left to the default handler.
    """
    default = loop.get_exception_handler()

    def handler(loop_, context):
        if context.get("message") == "Accept failed on a socket":
            suspect.set()
        if default is None:
            loop_.default_exception_handler(context)
        else:
            default(loop_, context)

    loop.set_exception_handler(handler)


async def listener_watchdog(site: web.TCPSite, suspect: asyncio.Event) -> None:
    """Confirm 8080 still accepts connections; re-arm it in place if not.

    Probes the proxy port on a timer, waking early when the accept handler
    above signals trouble. On a confirmed dead listener it stops and restarts
    the TCPSite, which builds a fresh listening socket through public aiohttp
    API — in-place recovery keeps the job queue, llama process tracking and
    idle timer intact, which a process restart would disturb. If re-arming
    fails LISTENER_REARM_MAX times we exit non-zero so PM2 rebuilds us; a dead
    gateway is worse than a restarted one.
    """
    consecutive_fail = 0
    rearm_failures = 0

    log.info(
        f"listener watchdog started — probing {PROXY_PORT} every {LISTENER_POLL_S}s"
    )
    try:
        while True:
            # Wake on the timer OR immediately if the accept loop just died.
            try:
                await asyncio.wait_for(suspect.wait(), timeout=LISTENER_POLL_S)
                log.error("listener watchdog: accept failure reported — checking 8080")
            except asyncio.TimeoutError:
                pass
            finally:
                suspect.clear()

            if await _port_open("127.0.0.1", PROXY_PORT):
                consecutive_fail = 0
                rearm_failures = 0
                continue

            consecutive_fail += 1
            log.warning(
                f"listener watchdog: {PROXY_PORT} not accepting "
                f"({consecutive_fail}/{LISTENER_FAIL_THRESHOLD})"
            )
            # One failed probe can just be load or a transient; require a repeat.
            if consecutive_fail < LISTENER_FAIL_THRESHOLD:
                continue

            log.error(f"listener watchdog: {PROXY_PORT} is DOWN — re-arming listener")
            try:
                await site.stop()
            except Exception as exc:
                # Expected when the socket is already closed under us; the
                # start() below is what actually matters.
                log.warning(f"listener watchdog: site.stop() failed: {exc}")
            try:
                await site.start()
            except Exception as exc:
                rearm_failures += 1
                log.error(
                    f"listener watchdog: re-arm failed "
                    f"({rearm_failures}/{LISTENER_REARM_MAX}): {exc}"
                )
            else:
                if await _port_open("127.0.0.1", PROXY_PORT):
                    log.info(f"listener watchdog: {PROXY_PORT} re-armed and accepting")
                    consecutive_fail = 0
                    rearm_failures = 0
                    continue
                rearm_failures += 1
                log.error(
                    f"listener watchdog: re-arm reported success but "
                    f"{PROXY_PORT} still refuses "
                    f"({rearm_failures}/{LISTENER_REARM_MAX})"
                )

            if rearm_failures >= LISTENER_REARM_MAX:
                log.critical(
                    f"listener watchdog: cannot restore {PROXY_PORT} after "
                    f"{rearm_failures} attempts — exiting so PM2 restarts the guardian"
                )
                # _exit, not sys.exit: we're inside a task, and a raised
                # SystemExit here would just be swallowed as a task exception.
                os._exit(1)
    except asyncio.CancelledError:
        log.info("listener watchdog cancelled")
        raise


# ─────────────────────────────────────────────────────────────────────────────
#  APP FACTORY + LIFECYCLE
# ─────────────────────────────────────────────────────────────────────────────


async def on_startup(app: web.Application) -> None:
    """Called once when the guardian boots. Kicks off background tasks."""
    # Shared aiohttp client session for upstream proxying + health checks.
    guardian._client = aiohttp.ClientSession()
    app["prewarm_task"] = asyncio.create_task(prewarm_watcher(app))
    app["slot_poller_task"] = asyncio.create_task(slot_activity_poller(app))
    app["enforcer_task"] = asyncio.create_task(enforce_single_llama(app))
    app["reaper_task"] = asyncio.create_task(idle_reaper(app))
    app["consult_restore_task"] = asyncio.create_task(consult_idle_restorer(app))
    app["queue_worker_task"] = asyncio.create_task(queue_worker(app))
    app["qwen_recovery_task"] = asyncio.create_task(qwen_session.recover_resting_model(guardian._client))
    app["qwen_reload_retry_task"] = asyncio.create_task(
        qwen_session.reload_retrier(lambda: getattr(guardian, "_client", None))
    )
    log.info(
        f"guardian up on {PROXY_HOST}:{PROXY_PORT} → {LLAMA_HOST}:{LLAMA_PORT} "
        f"(idle timeout {IDLE_TIMEOUT_MIN} min, prewarm ports {PREWARM_PORTS})"
    )


async def on_cleanup(app: web.Application) -> None:
    """Clean shutdown — cancel background tasks, close client."""
    for t in ("prewarm_task", "slot_poller_task", "enforcer_task", "reaper_task", "consult_restore_task", "queue_worker_task", "qwen_recovery_task", "qwen_reload_retry_task"):
        app[t].cancel()
    await asyncio.gather(
        app["prewarm_task"], app["slot_poller_task"], app["enforcer_task"], app["reaper_task"], app["consult_restore_task"], app["queue_worker_task"],
        app["qwen_recovery_task"], return_exceptions=True,
    )
    await guardian._client.close()
    guardian.job_store.close()
    log.info("guardian shut down")


def make_app() -> web.Application:
    app = web.Application(client_max_size=1024 * 1024 * 100)  # 100MB max request
    # Guardian's own health endpoint. Everything else proxies to llama.
    app.router.add_get("/__guardian/health", guardian_health)
    app.router.add_get("/__guardian/seats", guardian_seats)
    app.router.add_get("/__guardian/models", guardian_models)
    app.router.add_get("/__guardian/queues", guardian_queues)
    app.router.add_post("/__guardian/jobs", queue_submit)
    app.router.add_get("/__guardian/jobs/{job_id}", queue_status)
    app.router.add_post("/__guardian/jobs/{job_id}/cancel", queue_cancel)
    app.router.add_get("/__guardian/workers", worker_profiles)
    app.router.add_get("/__guardian/workers/descriptor/v1/{work_class}", worker_descriptor_v1)
    app.router.add_post("/__guardian/workers", worker_submit)
    app.router.add_post("/__guardian/sleep", guardian_sleep)
    app.router.add_post("/__guardian/swap", guardian_swap)
    app.router.add_post("/__guardian/tasks", task_submit)
    app.router.add_get("/__guardian/tasks/{task_id}", task_status)
    app.router.add_get("/__guardian/approvals", approvals_list)
    app.router.add_get("/__guardian/alerts", alerts_list)
    app.router.add_post("/__guardian/approvals/{approval_id}/decide", approvals_decide)
    # Catch-all proxy: any method, any path → llama.
    app.router.add_route("*", "/{tail:.*}", proxy_handler)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


async def serve() -> None:
    """Run the guardian under a watchdog that can rebuild the listener.

    This is the AppRunner/TCPSite expansion of what web.run_app() does, kept
    explicit for one reason: run_app owns its site privately, and recovering
    from a closed listening socket requires calling stop()/start() on that
    site. See LISTENER_POLL_S for the failure this exists to survive.
    """
    runner = web.AppRunner(
        make_app(),
        access_log=None,  # we log transitions, not every request
    )
    await runner.setup()  # fires on_startup
    site = web.TCPSite(runner, host=PROXY_HOST, port=PROXY_PORT)
    await site.start()

    suspect = asyncio.Event()
    install_accept_failure_handler(asyncio.get_running_loop(), suspect)
    watchdog = asyncio.create_task(listener_watchdog(site, suspect))

    try:
        await asyncio.Event().wait()  # serve until killed
    finally:
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        await runner.cleanup()  # fires on_cleanup


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        pass

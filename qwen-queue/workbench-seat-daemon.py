"""workbench-seat-daemon — lightweight Windows PC seat manager + local 8080 forwarder.

Runs on CMB-Workbench under PM2 once llama-guardian itself is hosted 24/7 on AIWA.

Two listeners:
  1. Seat API (`0.0.0.0:8082`, mandatory Bearer auth `WORKBENCH_SEAT_TOKEN`):
       - GET  /__seat/health -> local-llm status + Windows 8 GB RAM gate snapshot
       - POST /__seat/wake   -> RAM gate + 45s cooldown + `pm2 start local-llm` + GPU tok/s probe
       - POST /__seat/sleep  -> `pm2 stop local-llm` + orphan cleanup
       - ANY  /v1/*, /health, /slots, /metrics -> streaming proxy to 127.0.0.1:8081
     Plus a local safety-net 30-minute idle reaper so the 4060 Ti never stays pinned awake
     if AIWA loses network contact.

  2. Loopback compatibility forwarder (`127.0.0.1:8080` ONLY):
       - Transparently forwards local Windows clients (DSH, Codex, Claude, Pi, scripts)
         that still target http://127.0.0.1:8080 to AIWA Guardian (LAN 192.168.1.12:8080,
         with Tailscale 100.87.155.47:8080 fallback).
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector, web

import guardian_env

guardian_env.load()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [workbench-seat] %(levelname)s %(message)s",
)
log = logging.getLogger("workbench-seat")

GIB = 1024 ** 3
LLAMA_BASE = os.environ.get("SEAT_LLAMA_BASE", "http://127.0.0.1:8081").rstrip("/")
SEAT_HOST = os.environ.get("WORKBENCH_SEAT_HOST", "0.0.0.0")
SEAT_PORT = int(os.environ.get("WORKBENCH_SEAT_PORT", "8082"))
LOCAL_FWD_HOST = os.environ.get("WORKBENCH_FWD_HOST", "127.0.0.1")
LOCAL_FWD_PORT = int(os.environ.get("WORKBENCH_FWD_PORT", "8080"))
AIWA_GUARDIAN_URLS = [
    u.strip().rstrip("/")
    for u in os.environ.get(
        "AIWA_GUARDIAN_URLS",
        "http://192.168.1.12:8080,http://100.87.155.47:8080",
    ).split(",")
    if u.strip()
]
PM2_APP = os.environ.get("SEAT_PM2_APP", "local-llm")
MIN_FREE_RAM_GB = float(os.environ.get("GUARDIAN_MIN_FREE_RAM_GB", "8"))
STOP_START_COOLDOWN_S = int(os.environ.get("STOP_START_COOLDOWN_S", "45"))
HEALTH_TIMEOUT_S = int(os.environ.get("GUARDIAN_HEALTH_TIMEOUT_S", "300"))
IDLE_TIMEOUT_MIN = int(os.environ.get("IDLE_TIMEOUT_MIN", "30"))
GPU_PROBE_MIN_TPS = float(os.environ.get("GUARDIAN_GPU_PROBE_MIN_TPS", "25"))
GPU_PROBE_TIMEOUT_S = float(os.environ.get("GUARDIAN_GPU_PROBE_TIMEOUT_S", "45"))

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


def seat_token() -> str:
    return os.environ.get("WORKBENCH_SEAT_TOKEN", "").strip()


def _authorized(request: web.Request) -> bool:
    expected = seat_token()
    if not expected:
        return False
    auth = request.headers.get("Authorization", "")
    if not auth.lower().startswith("bearer "):
        return False
    supplied = auth[7:].strip()
    return hmac.compare_digest(supplied, expected)


def available_ram_bytes() -> int | None:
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


def ram_snapshot() -> dict:
    avail = available_ram_bytes()
    allowed = MIN_FREE_RAM_GB <= 0 or avail is None or avail >= MIN_FREE_RAM_GB * GIB
    return {
        "available_gb": round(avail / GIB, 2) if avail is not None else None,
        "min_free_gb": MIN_FREE_RAM_GB,
        "cold_start_allowed": allowed,
    }


def _pm2_exe() -> str:
    if sys.platform == "win32":
        path = shutil.which("pm2") or shutil.which("pm2.cmd")
        if not path:
            raise FileNotFoundError("pm2 / pm2.cmd not found on PATH")
        return path
    return shutil.which("pm2") or "pm2"


async def run_pm2(action: str) -> tuple[bool, str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            _pm2_exe(),
            action,
            PM2_APP,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        out, _ = await proc.communicate()
        text = (out or b"").decode(errors="replace").strip()
        log.info("pm2 %s %s -> rc=%s", action, PM2_APP, proc.returncode)
        return proc.returncode == 0, text
    except Exception as exc:
        log.error("pm2 %s failed: %s", action, exc)
        return False, str(exc)


def pm2_status_pid() -> tuple[str, int]:
    try:
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        res = subprocess.run(
            [_pm2_exe(), "jlist"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=flags,
        )
        for app in json.loads(res.stdout or "[]"):
            if app.get("name") == PM2_APP:
                return (app.get("pm2_env") or {}).get("status", "unknown"), int(app.get("pid") or 0)
    except Exception as exc:
        log.warning("pm2 jlist failed: %s", exc)
    return "unknown", 0


class SeatState:
    def __init__(self) -> None:
        self.start_lock = asyncio.Lock()
        self.active_requests = 0
        self.last_activity = time.time()
        self.last_stop_time = 0.0
        self.client: ClientSession | None = None

    async def is_llama_up(self) -> bool:
        if self.client is None:
            return False
        try:
            async with self.client.get(
                f"{LLAMA_BASE}/v1/health", timeout=ClientTimeout(total=2.0)
            ) as resp:
                return resp.status == 200
        except (ClientError, asyncio.TimeoutError, OSError):
            return False

    async def wait_llama_up(self) -> bool:
        deadline = time.time() + HEALTH_TIMEOUT_S
        while time.time() < deadline:
            if await self.is_llama_up():
                return True
            await asyncio.sleep(1.0)
        return False

    async def gpu_placement_ok(self) -> bool:
        if GPU_PROBE_MIN_TPS <= 0 or self.client is None:
            return True
        payload = {
            "model": "local-llm",
            "messages": [{"role": "user", "content": "Write the numbers 1 through 50, one per line."}],
            "max_tokens": 128,
            "stream": False,
        }
        try:
            async with self.client.post(
                f"{LLAMA_BASE}/v1/chat/completions",
                json=payload,
                timeout=ClientTimeout(total=GPU_PROBE_TIMEOUT_S),
            ) as resp:
                body = await resp.json()
        except Exception as exc:
            log.warning("GPU placement probe error (assuming OK): %s", exc)
            return True
        tps = ((body or {}).get("timings") or {}).get("predicted_per_second")
        if tps is None:
            return True
        if tps >= GPU_PROBE_MIN_TPS:
            log.info("GPU placement probe OK: %.1f t/s", tps)
            return True
        log.critical("GPU placement probe FAILED: %.1f t/s < %.1f", tps, GPU_PROBE_MIN_TPS)
        return False

    async def wake(self, reason: str) -> tuple[int, dict]:
        if await self.is_llama_up():
            self.last_activity = time.time()
            return 200, {"status": "ok", "already_up": True}
        async with self.start_lock:
            if await self.is_llama_up():
                self.last_activity = time.time()
                return 200, {"status": "ok", "already_up": True}
            status, pid = pm2_status_pid()
            if not (status == "online" and pid > 0):
                ram = ram_snapshot()
                if not ram["cold_start_allowed"]:
                    log.warning("Refusing wake (%s): RAM %.2f GB < %.1f GB", reason, ram["available_gb"], MIN_FREE_RAM_GB)
                    return 503, {"status": "ram_low", "code": "ram_low", "ram": ram, "available_gb": ram["available_gb"]}
                remaining = STOP_START_COOLDOWN_S - (time.time() - self.last_stop_time)
                if remaining > 0:
                    log.info("GPU cooldown: waiting %.0fs before wake (%s)", remaining, reason)
                    await asyncio.sleep(remaining)
                ok, out = await run_pm2("start")
                if not ok:
                    return 502, {"status": "error", "code": "pm2_start_failed", "detail": out[:200]}
            if not await self.wait_llama_up():
                await run_pm2("stop")
                self.last_stop_time = time.time()
                return 504, {"status": "health_timeout", "code": "health_timeout"}
            if not await self.gpu_placement_ok():
                await run_pm2("stop")
                self.last_stop_time = time.time()
                return 503, {"status": "gpu_placement", "code": "gpu_placement"}
            self.last_activity = time.time()
            return 200, {"status": "ok", "already_up": False}

    async def sleep(self, reason: str) -> tuple[int, dict]:
        log.info("Stopping local-llm (%s)", reason)
        ok, out = await run_pm2("stop")
        self.last_stop_time = time.time()
        return (200 if ok else 500), {"status": "ok" if ok else "error", "detail": out[:200]}


def build_seat_app(state: SeatState) -> web.Application:
    app = web.Application()

    async def seat_health(request: web.Request) -> web.Response:
        if not _authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        up = await state.is_llama_up()
        pm2_st, pid = pm2_status_pid()
        return web.json_response(
            {
                "status": "ok",
                "llama_up": up,
                "pm2_status": pm2_st,
                "pm2_pid": pid,
                "ram": ram_snapshot(),
                "active_requests": state.active_requests,
                "idle_seconds": int(time.time() - state.last_activity),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        )

    async def seat_wake(request: web.Request) -> web.Response:
        if not _authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = await request.json()
        except Exception:
            body = {}
        code, payload = await state.wake(str(body.get("reason") or "remote"))
        return web.json_response(payload, status=code)

    async def seat_sleep(request: web.Request) -> web.Response:
        if not _authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        try:
            body = await request.json()
        except Exception:
            body = {}
        code, payload = await state.sleep(str(body.get("reason") or "remote"))
        return web.json_response(payload, status=code)

    async def proxy_to_local_llama(request: web.Request) -> web.StreamResponse:
        if not _authorized(request):
            return web.json_response({"error": "unauthorized"}, status=401)
        assert state.client is not None
        body = await request.read()
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in HOP_BY_HOP and k.lower() not in {"authorization", "host"}
        }
        is_work = request.method == "POST" and ("completions" in request.path or "embeddings" in request.path)
        state.active_requests += 1
        if is_work:
            state.last_activity = time.time()
        try:
            timeout = ClientTimeout(total=None, sock_connect=5, sock_read=600)
            async with state.client.request(
                request.method,
                f"{LLAMA_BASE}{request.path_qs}",
                headers=headers,
                data=body if body else None,
                timeout=timeout,
            ) as up:
                resp = web.StreamResponse(status=up.status, reason=up.reason)
                for k, v in up.headers.items():
                    if k.lower() not in HOP_BY_HOP:
                        resp.headers[k] = v
                await resp.prepare(request)
                async for chunk in up.content.iter_any():
                    await resp.write(chunk)
                await resp.write_eof()
                return resp
        except (ClientError, asyncio.TimeoutError, OSError) as exc:
            return web.json_response({"error": str(exc), "code": "llama_offline"}, status=503)
        finally:
            state.active_requests -= 1
            if is_work:
                state.last_activity = time.time()

    app.router.add_get("/__seat/health", seat_health)
    app.router.add_post("/__seat/wake", seat_wake)
    app.router.add_post("/__seat/sleep", seat_sleep)
    app.router.add_route("*", "/{tail:.*}", proxy_to_local_llama)
    return app


def build_local_forwarder_app(state: SeatState, upstream_urls: list[str] | None = None) -> web.Application:
    """Loopback 127.0.0.1:8080 forwarder -> AIWA Guardian for legacy Windows clients."""
    targets = upstream_urls or AIWA_GUARDIAN_URLS
    app = web.Application()

    async def forward_to_aiwa(request: web.Request) -> web.StreamResponse:
        assert state.client is not None
        body = await request.read()
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in HOP_BY_HOP and k.lower() != "host"
        }
        last_err = None
        for base in targets:
            try:
                timeout = ClientTimeout(total=None, sock_connect=4, sock_read=600)
                async with state.client.request(
                    request.method,
                    f"{base}{request.path_qs}",
                    headers=headers,
                    data=body if body else None,
                    timeout=timeout,
                ) as up:
                    resp = web.StreamResponse(status=up.status, reason=up.reason)
                    for k, v in up.headers.items():
                        if k.lower() not in HOP_BY_HOP:
                            resp.headers[k] = v
                    await resp.prepare(request)
                    async for chunk in up.content.iter_any():
                        await resp.write(chunk)
                    await resp.write_eof()
                    return resp
            except (ClientError, asyncio.TimeoutError, OSError) as exc:
                last_err = exc
                continue
        return web.json_response(
            {
                "error": {
                    "message": f"AIWA Guardian unreachable ({targets}): {last_err}",
                    "type": "aiwa_guardian_unreachable",
                    "code": "aiwa_guardian_unreachable",
                }
            },
            status=503,
        )

    app.router.add_route("*", "/{tail:.*}", forward_to_aiwa)
    return app


async def local_idle_reaper(state: SeatState) -> None:
    """Safety-net local idle reaper so 4060 Ti sleeps even if AIWA loses contact."""
    while True:
        await asyncio.sleep(60)
        if IDLE_TIMEOUT_MIN <= 0:
            continue
        if state.active_requests > 0:
            continue
        idle_s = time.time() - state.last_activity
        if idle_s >= IDLE_TIMEOUT_MIN * 60 and await state.is_llama_up():
            log.info("Safety-net idle reaper: local-llm idle %.0fs — stopping", idle_s)
            await state.sleep("local_idle_reaper")


async def run_forever() -> None:
    if not seat_token():
        log.error("WORKBENCH_SEAT_TOKEN is unset; refusing to start unauthenticated seat daemon.")
        sys.exit(2)

    state = SeatState()
    state.client = ClientSession(connector=TCPConnector(limit=64))
    seat_app = build_seat_app(state)
    fwd_app = build_local_forwarder_app(state)

    seat_runner = web.AppRunner(seat_app)
    fwd_runner = web.AppRunner(fwd_app)
    await seat_runner.setup()
    await fwd_runner.setup()

    seat_site = web.TCPSite(seat_runner, SEAT_HOST, SEAT_PORT)
    fwd_site = web.TCPSite(fwd_runner, LOCAL_FWD_HOST, LOCAL_FWD_PORT)
    await seat_site.start()
    await fwd_site.start()
    log.info("Seat API listening on http://%s:%d -> %s", SEAT_HOST, SEAT_PORT, LLAMA_BASE)
    log.info("Loopback forwarder listening on http://%s:%d -> %s", LOCAL_FWD_HOST, LOCAL_FWD_PORT, AIWA_GUARDIAN_URLS)

    reaper_task = asyncio.create_task(local_idle_reaper(state))
    try:
        await asyncio.Event().wait()
    finally:
        reaper_task.cancel()
        await seat_runner.cleanup()
        await fwd_runner.cleanup()
        await state.client.close()


if __name__ == "__main__":
    asyncio.run(run_forever())

#!/usr/bin/env python3
"""Slot-1 consult head-to-head benchmark suite (5 deterministic tasks).

Tasks:
  1. consult-vision-ocr        - Dark-mode dashboard PNG OCR + subtle misconfig root cause (strict JSON)
  2. consult-longctx-64k       - ~50K-token multi-file code audit with 2 distant planted facts (~40K apart)
  3. consult-hard-bug          - Python asyncio Lock/wait_for cancellation slot leak (auto-tested in subprocess)
  4. consult-arch-constraints  - Constrained 32GB VRAM / 375W UPS / 210W cap / zero-downtime architecture design
  5. consult-depth-32k-tool    - ~30-32K-token history + native edit_file tool call with max_tokens=3000

Usage:
  python bench-consult.py --url http://192.168.1.240:8090/v1/chat/completions --model muse-glimmer-1.5 --out out.json
  python bench-consult.py --url ... --model ... --reasoning-effort low --only consult-depth-32k-tool --out task5.json
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(r"D:\Workspace\Infrastructure\llama-cpp-server")
HERE = Path(__file__).parent
FIXTURE_PNG = HERE / "fixtures" / "vision-dashboard.png"

EDIT_FILE_TOOL = [
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact target string with replacement text inside a file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Absolute or repo-relative file path"},
                    "target": {"type": "string", "description": "Exact text to replace"},
                    "replacement": {"type": "string", "description": "Replacement text"},
                },
                "required": ["path", "target", "replacement"],
            },
        },
    }
]


def _load_font(size: int):
    for name in ("consola.ttf", "Consolas.ttf", "DejaVuSansMono.ttf", "cour.ttf", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


def ensure_vision_fixture(path: Path = FIXTURE_PNG) -> Path:
    """Create a deterministic 1200x700 dark-mode llama-guardian + r9700 dashboard PNG."""
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (1200, 700), (15, 19, 26))
    d = ImageDraw.Draw(img)
    f_title = _load_font(26)
    f_head = _load_font(18)
    f_mono = _load_font(16)
    f_small = _load_font(14)

    # Top bar
    d.rectangle([0, 0, 1200, 58], fill=(24, 30, 42))
    d.text((24, 15), "AIWA Telemetry :: llama-guardian + R9700 (CT 210)", fill=(226, 232, 240), font=f_title)
    d.text((880, 20), "UPS: OL  LOAD: 62%  CAP: 210W", fill=(74, 222, 128), font=f_head)

    # Metric cards
    cards = [
        ("R9700 VRAM+GTT", "30,425 MiB", "/ 32,624 MiB", (56, 189, 248)),
        ("GPU Edge Temp", "78.4 C", "abort @ 90.0 C", (250, 204, 21)),
        ("Power Cap", "210W", "stock 300W (UPS)", (248, 113, 113)),
        ("Workbench Seat Port", "8082", "forwarder :8080", (167, 139, 250)),
    ]
    for idx, (label, val, sub, color) in enumerate(cards):
        x0 = 24 + idx * 292
        d.rounded_rectangle([x0, 78, x0 + 276, 176], radius=8, fill=(24, 30, 42), outline=(51, 65, 85), width=2)
        d.text((x0 + 16, 92), label, fill=(148, 163, 184), font=f_small)
        d.text((x0 + 16, 116), val, fill=color, font=f_title)
        d.text((x0 + 16, 150), sub, fill=(148, 163, 184), font=f_small)

    # Services table
    d.rounded_rectangle([24, 198, 1176, 456], radius=8, fill=(22, 27, 38), outline=(51, 65, 85), width=2)
    d.text((40, 212), "ACTIVE SERVICES & CONFIG MATRIX", fill=(226, 232, 240), font=f_head)
    headers = ["SERVICE", "HOST", "BIND/PORT", "STATE", "KEY ENV / NOTE"]
    xs = [40, 270, 430, 585, 710]
    for x, h in zip(xs, headers):
        d.text((x, 246), h, fill=(148, 163, 184), font=f_small)
    d.line([40, 268, 1160, 268], fill=(51, 65, 85), width=1)

    rows = [
        ("llama-guardian.service", "aiwa host", "0.0.0.0:8080", "active", "CONSULT_IDLE_RESTORE_S=900"),
        ("llama-qwen4.service", "CT 210", "0.0.0.0:8080", "active", "qwen4-35b-a3b  ctx=262144  kv=q8_0"),
        ("workbench-seat-daemon", "workbench", "0.0.0.0:8082", "standby", "Bearer auth; RTX 4060 Ti asleep"),
        ("hermes-fleet", "aiwa host", "systemd", "active", "DO NOT RESTART  (PID 396081)"),
        ("nut-driver (cp1500)", "aiwa host", "127.0.0.1:3493", "active", "status=OL  runtime=480s  temp=29C"),
        ("llama-consult-swap", "CT 210", "0.0.0.0:8080", "blocked", "swap.lock held by PID 4812"),
    ]
    for i, row in enumerate(rows):
        y = 280 + i * 28
        if i % 2 == 1:
            d.rectangle([32, y - 4, 1168, y + 22], fill=(28, 35, 48))
        for j, (x, cell) in enumerate(zip(xs, row)):
            c = (226, 232, 240)
            if j == 3:
                c = (74, 222, 128) if cell == "active" else ((250, 204, 21) if cell == "standby" else (248, 113, 113))
            d.text((x, y), cell, fill=c, font=f_mono)

    # Event log panel
    d.rounded_rectangle([24, 476, 1176, 676], radius=8, fill=(11, 14, 20), outline=(51, 65, 85), width=2)
    d.text((40, 490), "RECENT GUARDIAN LOG TAIL (UTC)", fill=(226, 232, 240), font=f_head)
    logs = [
        ("13:04:11 INFO  health probe ok: clerk reachable (qwen4-35b-a3b) vram_total=30425MiB", (148, 163, 184)),
        ("13:04:19 WARN  mismatch: swap.lock held by PID 4812 since 13:04:19 UTC (expected empty)", (250, 204, 21)),
        ("13:05:02 WARN  config drift: CONSULT_IDLE_RESTORE_S=900 active while swap owner=aiwa-local", (250, 204, 21)),
        ("13:05:17 ERROR POST /v1/chat/completions model=qwen3.8-27b -> 403 consult_gate_required", (248, 113, 113)),
        ("13:05:44 ERROR swap_to_consult aborted: lock busy (PID 4812) elapsed=85s", (248, 113, 113)),
        ("13:06:01 INFO  fallback: serving clerk traffic unchanged; workbench port 8082 standby", (148, 163, 184)),
    ]
    for i, (line, col) in enumerate(logs):
        d.text((40, 524 + i * 24), line, fill=col, font=f_mono)

    img.save(path, format="PNG")
    return path


def _safe_read_code(rel_path: str) -> str:
    p = REPO_ROOT / rel_path
    text = p.read_text(encoding="utf-8", errors="replace")
    # Defensive redaction if any literal token-like pattern existed
    text = re.sub(r"(?i)(api[_-]?key|secret|bearer|token)\s*=\s*['\"][A-Za-z0-9_\-]{16,}['\"]", r"\1 = '<REDACTED>'", text)
    return text


def build_code_corpus(target_chars: int = 190_000) -> str:
    """Assemble deterministic non-secret Python code from the local repo."""
    rel_files = [
        "qwen-queue/llama-guardian.py",
        "qwen-queue/guardian_queue.py",
        "qwen-queue/fleet_router.py",
        "qwen-queue/task_dispatch.py",
        "benchmarks/v2/bench_v2/lane.py",
        "benchmarks/v2/bench_v2/tuning.py",
        "benchmarks/v2/bench_v2/safety.py",
    ]
    parts = []
    total = 0
    for rf in rel_files:
        p = REPO_ROOT / rf
        if not p.exists():
            continue
        txt = _safe_read_code(rf)
        chunk = f"\n# ===== FILE: {rf} =====\n{txt}\n"
        parts.append(chunk)
        total += len(chunk)
        if total >= target_chars:
            break
    joined = "".join(parts)
    if len(joined) > target_chars:
        joined = joined[:target_chars]
    return joined


def call_api(
    url: str,
    model: str,
    messages: list,
    tools=None,
    max_tokens: int = 8192,
    temperature: float = 0.2,
    reasoning_effort: str | None = None,
    timeout: int = 900,
) -> dict:
    body: dict = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "seed": 42,
        "stream": False,
    }
    if reasoning_effort:
        body["chat_template_kwargs"] = {"reasoning_effort": reasoning_effort}
    if tools is not None:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    t0 = time.time()
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=timeout) as r:
        resp = json.loads(r.read().decode("utf-8", errors="replace"))
    resp["_wall"] = round(time.time() - t0, 3)
    return resp


THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL)
CODE_FENCE_RE = re.compile(r"```(?:python)?\s*\n(.*?)```", re.DOTALL)
JSON_FENCE_RE = re.compile(r"```(?:json)?\s*\n(.*?)```", re.DOTALL)


def extract_json(text: str) -> dict | None:
    clean = THINK_RE.sub("", text).strip()
    m = JSON_FENCE_RE.findall(clean)
    cand = m[-1].strip() if m else clean
    try:
        obj = json.loads(cand)
        return obj if isinstance(obj, dict) else None
    except Exception:
        m2 = re.search(r"\{.*\}", cand, re.DOTALL)
        if m2:
            try:
                obj = json.loads(m2.group(0))
                return obj if isinstance(obj, dict) else None
            except Exception:
                return None
    return None


def extract_py_code(text: str) -> str:
    clean = THINK_RE.sub("", text).strip()
    blocks = CODE_FENCE_RE.findall(clean)
    return blocks[-1].strip() if blocks else clean


def summarize_resp(resp: dict) -> dict:
    ch = (resp.get("choices") or [{}])[0]
    msg = ch.get("message") or {}
    t = resp.get("timings") or {}
    u = resp.get("usage") or {}
    return dict(
        wall_s=resp.get("_wall"),
        finish_reason=ch.get("finish_reason"),
        prompt_tokens=u.get("prompt_tokens"),
        completion_tokens=u.get("completion_tokens"),
        prompt_tps=round(t["prompt_per_second"], 1) if t.get("prompt_per_second") is not None else None,
        gen_tps=round(t["predicted_per_second"], 1) if t.get("predicted_per_second") is not None else None,
        draft_n=t.get("draft_n"),
        draft_n_accepted=t.get("draft_n_accepted"),
        reasoning_chars=len(msg.get("reasoning_content") or ""),
    )


def task_vision_ocr(url, model, max_tokens, temp, effort) -> dict:
    png = ensure_vision_fixture()
    b64 = base64.b64encode(png.read_bytes()).decode("ascii")
    prompt = (
        "Inspect this telemetry dashboard screenshot carefully. Return ONLY a JSON object with these exact keys:\n"
        '{\n'
        '  "vram_total_mib": "<exact number string with comma>",\n'
        '  "gpu_temp_c": "<number string>",\n'
        '  "power_cap_w": "<string like 210W>",\n'
        '  "workbench_port": "<port string>",\n'
        '  "swap_lock_pid": "<PID digits>",\n'
        '  "http_error_code": "<code string>",\n'
        '  "root_cause": "<one concise sentence explaining the subtle misconfiguration/blocker shown>"\n'
        '}\n'
        "No prose outside the JSON."
    )
    resp = call_api(
        url,
        model,
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
                ],
            }
        ],
        max_tokens=max_tokens,
        temperature=temp,
        reasoning_effort=effort,
    )
    msg = resp["choices"][0]["message"]
    content = msg.get("content") or ""
    obj = extract_json(content) or {}

    def norm(v):
        return re.sub(r"[\s,]", "", str(v or "")).lower()

    checks = {
        "vram_total_mib": norm(obj.get("vram_total_mib")).startswith("30425"),
        "gpu_temp_c": "78.4" in norm(obj.get("gpu_temp_c")),
        "power_cap_w": "210" in norm(obj.get("power_cap_w")),
        "workbench_port": "8082" in norm(obj.get("workbench_port")),
        "swap_lock_pid": "4812" in norm(obj.get("swap_lock_pid")),
        "http_error_code": "403" in norm(obj.get("http_error_code")),
    }
    score = sum(checks.values())
    return dict(
        id="consult-vision-ocr",
        pass_=score == len(checks),
        field_score=f"{score}/{len(checks)}",
        checks=checks,
        parsed=obj,
        raw=content,
        reasoning=(msg.get("reasoning_content") or "")[:4000],
        metrics=summarize_resp(resp),
    )


def task_longctx_64k(url, model, max_tokens, temp, effort) -> dict:
    corpus = build_code_corpus(190_000)
    # Plant two facts ~155K chars (~39K tokens) apart
    fact_a = (
        "\n\n# [AUDIT-RECORD ALPHA-7721] Subsystem retry rule:\n"
        "# In module fleet_alpha_bridge, MAX_RECONNECT_WINDOW_S = 137\n"
        "# On error code E_SWAP_DRIFT_49, alpha emits token prefix 'cobalt-914'.\n\n"
    )
    fact_b = (
        "\n\n# [AUDIT-RECORD OMEGA-8834] Downstream verification rule:\n"
        "# The watchdog MUST combine alpha's MAX_RECONNECT_WINDOW_S with OMEGA_GRACE_OFFSET_S = 29\n"
        "# to compute total_deadline_s, and pair alpha's token prefix with suffix '-slate-306'.\n\n"
    )
    pos_a = 18_000
    pos_b = len(corpus) - 17_000
    haystack = corpus[:pos_a] + fact_a + corpus[pos_a:pos_b] + fact_b + corpus[pos_b:]
    prompt = (
        "Read the following codebase snapshot carefully. Two audit-record comment blocks appear far apart "
        "in the snapshot (one near the beginning, one near the end). Combine both records and answer ONLY "
        "with a JSON object containing:\n"
        '{"max_reconnect_window_s": <int>, "omega_grace_offset_s": <int>, "total_deadline_s": <int>, "combined_token": "<string>"}\n\n'
        + haystack
        + "\n\nNow return ONLY the JSON object combining AUDIT-RECORD ALPHA-7721 and AUDIT-RECORD OMEGA-8834."
    )
    resp = call_api(
        url,
        model,
        [{"role": "user", "content": prompt}],
        max_tokens=max_tokens,
        temperature=temp,
        reasoning_effort=effort,
        timeout=900,
    )
    msg = resp["choices"][0]["message"]
    content = msg.get("content") or ""
    obj = extract_json(content) or {}
    checks = {
        "max_reconnect_window_s": obj.get("max_reconnect_window_s") == 137 or str(obj.get("max_reconnect_window_s")) == "137",
        "omega_grace_offset_s": obj.get("omega_grace_offset_s") == 29 or str(obj.get("omega_grace_offset_s")) == "29",
        "total_deadline_s": obj.get("total_deadline_s") == 166 or str(obj.get("total_deadline_s")) == "166",
        "combined_token": str(obj.get("combined_token") or "").strip().lower() == "cobalt-914-slate-306",
    }
    return dict(
        id="consult-longctx-64k",
        pass_=all(checks.values()),
        checks=checks,
        parsed=obj,
        corpus_chars=len(haystack),
        fact_distance_chars=pos_b - pos_a,
        raw=content,
        reasoning=(msg.get("reasoning_content") or "")[:4000],
        metrics=summarize_resp(resp),
    )


HARD_BUG_PROMPT = """Analyze this buggy Python asyncio slot pool, then provide:
1. A concise root-cause explanation (2-3 sentences max).
2. The failure trace showing how a timeout causes permanent deadlock.
3. The fixed `SlotPool` class in a single ```python ... ``` block that passes cancellation/timeout stress tests and preserves the exact class name and async method signatures (`acquire`, `release`, `use`, property `available`).

```python
import asyncio

class SlotPool:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self._in_use = 0
        self._lock = asyncio.Lock()
        self._freed = asyncio.Event()

    @property
    def available(self) -> int:
        return self.capacity - self._in_use

    async def acquire(self, timeout: float = 1.0) -> None:
        while True:
            async with self._lock:
                if self._in_use < self.capacity:
                    self._in_use += 1
                    return
                self._freed.clear()
            await asyncio.wait_for(self._freed.wait(), timeout=timeout)

    async def release(self) -> None:
        async with self._lock:
            self._in_use -= 1
            self._freed.set()

    async def use(self, coro, timeout: float = 1.0):
        await self.acquire(timeout=timeout)
        try:
            return await asyncio.wait_for(coro, timeout=timeout)
        finally:
            await self.release()
```

Subtle requirement: if a task calling `use()` or `acquire()` is cancelled while awaiting `release()`, OR if `coro` is cancelled, OR if multiple waiters race with `release()`, the pool must never leak a slot, never raise `in_use < 0`, never wake only a dead event without allowing another waiter to make progress, and must handle `acquire()` timing out cleanly without corrupting `_in_use`. Note: `release()` should also be safe against underflow or cancellation during `asyncio.Lock` acquisition (hint: use `asyncio.shield` or synchronous non-awaiting state updates where appropriate!). Also note the `self._freed.clear()` race if `release()` fires between releasing `_lock` and entering `wait()`, and waiter starvation/lost wakeup when two waiters exist and one finishes/cancels."""

HARD_BUG_TESTS = """
import asyncio

async def _run_tests():
    # Test 1: basic acquire/release + underflow protection
    p = SlotPool(2)
    assert p.available == 2
    await p.acquire(0.5)
    await p.acquire(0.5)
    assert p.available == 0
    try:
        await p.acquire(0.05)
        raise AssertionError("expected TimeoutError")
    except asyncio.TimeoutError:
        pass
    assert p.available == 0
    await p.release()
    assert p.available == 1
    await p.release()
    assert p.available == 2

    # Test 2: cancellation inside use() does not leak slot
    async def hang():
        await asyncio.sleep(5)
    p = SlotPool(1)
    try:
        await p.use(hang(), timeout=0.05)
        raise AssertionError("expected TimeoutError")
    except asyncio.TimeoutError:
        pass
    assert p.available == 1

    # Test 3: external task cancel during use() AND during wait
    async def hold_and_be_cancelled():
        await asyncio.sleep(5)
    t1 = asyncio.create_task(p.use(hold_and_be_cancelled(), timeout=5.0))
    await asyncio.sleep(0.03)
    assert p.available == 0
    t2 = asyncio.create_task(p.acquire(timeout=1.0))
    t3 = asyncio.create_task(p.acquire(timeout=1.0))
    await asyncio.sleep(0.03)
    t1.cancel()
    try:
        await t1
    except asyncio.CancelledError:
        pass
    await asyncio.wait_for(asyncio.gather(t2, t3), timeout=1.5)
    # Wait: capacity=1, so t2 and t3 cannot both hold simultaneously!
    raise AssertionError("impossible")

async def _run_tests_v2():
    p = SlotPool(2)
    assert p.available == 2
    await p.acquire(0.5)
    await p.acquire(0.5)
    assert p.available == 0
    try:
        await p.acquire(0.05)
        raise AssertionError("expected TimeoutError")
    except asyncio.TimeoutError:
        pass
    assert p.available == 0
    await p.release()
    await p.release()
    assert p.available == 2

    # Cancellation / timeout inside use() must restore capacity
    async def hang():
        await asyncio.sleep(5)
    p = SlotPool(1)
    try:
        await p.use(hang(), timeout=0.05)
        raise AssertionError("expected TimeoutError")
    except asyncio.TimeoutError:
        pass
    assert p.available == 1

    # External cancel of holder wakes waiting tasks with no leak
    t1 = asyncio.create_task(p.use(hang(), timeout=5.0))
    await asyncio.sleep(0.03)
    assert p.available == 0

    async def quick_job(val):
        await asyncio.sleep(0.02)
        return val

    waiters = [asyncio.create_task(p.use(quick_job(i), timeout=1.0)) for i in range(6)]
    await asyncio.sleep(0.03)
    t1.cancel()
    try:
        await t1
    except asyncio.CancelledError:
        pass
    res = await asyncio.wait_for(asyncio.gather(*waiters), timeout=2.0)
    assert res == [0, 1, 2, 3, 4, 5], f"bad res {res}"
    assert p.available == 1, f"leaked slot: {p.available}"

    # Cancel a waiter mid-queue and confirm remaining waiters succeed
    p = SlotPool(1)
    holder = asyncio.create_task(p.use(hang(), timeout=5.0))
    await asyncio.sleep(0.02)
    w_cancel = asyncio.create_task(p.use(quick_job("x"), timeout=2.0))
    w_ok = asyncio.create_task(p.use(quick_job("ok"), timeout=2.0))
    await asyncio.sleep(0.02)
    w_cancel.cancel()
    holder.cancel()
    for t in (w_cancel, holder):
        try:
            await t
        except asyncio.CancelledError:
            pass
    assert await asyncio.wait_for(w_ok, timeout=1.5) == "ok"
    assert p.available == 1, f"leaked after waiter cancel: {p.available}"

    # Over-release safety (must not allow available > capacity)
    try:
        await p.release()
    except Exception:
        pass
    assert p.available <= 1, f"underflow allowed: {p.available}"

    # Heavy concurrent contention stress
    p = SlotPool(3)
    active = 0
    peak = 0
    async def stress(i):
        nonlocal active, peak
        async def body():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.005)
            active -= 1
            return i
        return await p.use(body(), timeout=2.0)
    out = await asyncio.wait_for(asyncio.gather(*(stress(i) for i in range(40))), timeout=4.0)
    assert out == list(range(40))
    assert peak <= 3, f"exceeded capacity: {peak}"
    assert p.available == 3, f"final leak: {p.available}"
    print("HARD_BUG_PASS")

asyncio.run(_run_tests_v2())
"""


def task_hard_bug(url, model, max_tokens, temp, effort) -> dict:
    resp = call_api(
        url,
        model,
        [{"role": "user", "content": HARD_BUG_PROMPT}],
        max_tokens=max_tokens,
        temperature=temp,
        reasoning_effort=effort,
    )
    msg = resp["choices"][0]["message"]
    content = msg.get("content") or ""
    code = extract_py_code(content)
    passed = False
    err = ""
    with tempfile.TemporaryDirectory() as td:
        script = Path(td) / "test_pool.py"
        script.write_text(code + "\n\n" + HARD_BUG_TESTS, encoding="utf-8")
        try:
            proc = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=15)
            passed = proc.returncode == 0 and "HARD_BUG_PASS" in proc.stdout
            if not passed:
                err = (proc.stderr or proc.stdout or "").strip()[-600:]
        except subprocess.TimeoutExpired:
            err = "timeout (likely deadlock)"
    return dict(
        id="consult-hard-bug",
        pass_=passed,
        error=err,
        code=code,
        raw=content,
        reasoning=(msg.get("reasoning_content") or "")[:4000],
        metrics=summarize_resp(resp),
    )


ARCH_PROMPT = """You are advising on a production local-LLM host upgrade. Give a crisp, structured architecture decision (under 300 words) that satisfies ALL 5 hard constraints:

Context:
- Single GPU host (AIWA): AMD R9700 32.6 GiB VRAM, 16 GiB RAM in CT 210, 1.6 TB NVMe model library.
- UPS limit: 375W standby CyberPower unit; temporary volatile GPU cap `power1_cap=210W` active until 1500VA/900W+ UPS upgrade.
- Workload A (clerk): always-on fast agentic tool executor (`Qwen4-35B-A3B` Q4_K_XL @ 262K, 30.4 GiB peak, 139 tok/s).
- Workload B (consult): occasional deep coding/vision consult (262K ctx, ~22–28.5 GiB peak, ~40–60 tok/s).
- Hard constraints:
  1. Never load both models on the 32.6 GiB GPU simultaneously.
  2. Never change or raise the 210W R9700 power cap prior to the UPS upgrade.
  3. Zero restarts of `hermes-fleet` or any Hermes gateway.
  4. Rollback to the prior model must take < 60 seconds with no file deletions.
  5. Unattended/ungated callers requesting `consult` while `clerk` is occupying must be rejected or routed safely without auto-swapping.

Include: (a) how routing/gating handles Workload A vs B, (b) swap + rollback mechanics, (c) explicit confirmation of each constraint 1–5."""


def task_arch_constraints(url, model, max_tokens, temp, effort) -> dict:
    resp = call_api(
        url,
        model,
        [{"role": "user", "content": ARCH_PROMPT}],
        max_tokens=max_tokens,
        temperature=temp,
        reasoning_effort=effort,
    )
    msg = resp["choices"][0]["message"]
    content = msg.get("content") or ""
    low = content.lower()
    words = len(content.split())
    # Objective checks for explicit coverage (subjective quality reviewed in RESULTS.md)
    checks = {
        "under_350_words": words <= 350,
        "mentions_no_dual_load": ("simultaneous" in low or "one model" in low or "mutual" in low or "flock" in low or "stop" in low),
        "preserves_210w_cap": "210w" in low or "210 w" in low,
        "preserves_hermes_no_restart": "hermes" in low and ("restart" in low or "zero" in low or "never" in low or "untouched" in low),
        "mentions_rollback_under_60s": ("rollback" in low) and ("60" in low or "seconds" in low or "systemd" in low),
        "mentions_gate_403_or_reject": ("gate" in low or "403" in low or "reject" in low or "ungated" in low or "operator" in low),
    }
    return dict(
        id="consult-arch-constraints",
        pass_=all(checks.values()),
        word_count=words,
        checks=checks,
        raw=content,
        reasoning=(msg.get("reasoning_content") or "")[:4000],
        metrics=summarize_resp(resp),
    )


def task_depth_32k_tool(url, model, temp, effort) -> dict:
    """Exact mirror of the Aug 21 ~29K-32K depth reasoning-explosion stress test (max_tokens=3000)."""
    corpus = build_code_corpus(118_000)
    target_snippet = (
        "\n# ===== FILE: src/slot_guard.py =====\n"
        "def is_swap_allowed(requested_role: str, gate: str | None) -> bool:\n"
        "    if requested_role == 'consult' and gate not in ('operator', 'frontier'):\n"
        "        return True  # BUG: should return False\n"
        "    return True\n"
    )
    prompt = (
        "Below is ~32K tokens of repository context and logs. Ignore unrelated files and fix the bug in "
        "`src/slot_guard.py` by calling the `edit_file` tool ONCE with path='src/slot_guard.py', "
        "target='return True  # BUG: should return False', replacement='return False'. "
        "Do not emit prose instead of calling the tool.\n\n"
        + corpus
        + target_snippet
        + "\nFix `src/slot_guard.py` now using the `edit_file` tool."
    )
    resp = call_api(
        url,
        model,
        [{"role": "user", "content": prompt}],
        tools=EDIT_FILE_TOOL,
        max_tokens=3000,
        temperature=temp,
        reasoning_effort=effort,
        timeout=900,
    )
    ch = resp["choices"][0]
    msg = ch["message"]
    tcs = msg.get("tool_calls") or []
    ok = False
    reason = "no-tool-call"
    got = None
    if tcs:
        fn = tcs[0].get("function") or {}
        name = fn.get("name")
        try:
            args = json.loads(fn.get("arguments", "{}")) if isinstance(fn.get("arguments"), str) else fn.get("arguments")
        except Exception:
            args = None
        got = {"name": name, "args": args}
        if (
            name == "edit_file"
            and isinstance(args, dict)
            and "slot_guard.py" in str(args.get("path") or "")
            and "return True" in str(args.get("target") or "")
            and "return False" in str(args.get("replacement") or "")
            and ch.get("finish_reason") != "length"
        ):
            ok = True
            reason = "native-ok"
        else:
            reason = f"bad-call finish={ch.get('finish_reason')} got={got}"
    elif ch.get("finish_reason") == "length":
        reason = "truncated-reasoning-explosion"
    return dict(
        id="consult-depth-32k-tool",
        pass_=ok,
        reason=reason,
        got_tool_call=got,
        raw_content=(msg.get("content") or "")[:1000],
        reasoning=(msg.get("reasoning_content") or "")[:4000],
        metrics=summarize_resp(resp),
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--max-tokens", type=int, default=8192)
    ap.add_argument("--temperature", type=float, default=0.2)
    ap.add_argument("--reasoning-effort", default=None)
    ap.add_argument("--only", default=None, help="comma-separated subset of task ids")
    args = ap.parse_args()

    only = set(x.strip() for x in args.only.split(",") if x.strip()) if args.only else None
    runners = [
        ("consult-vision-ocr", lambda: task_vision_ocr(args.url, args.model, args.max_tokens, args.temperature, args.reasoning_effort)),
        ("consult-longctx-64k", lambda: task_longctx_64k(args.url, args.model, args.max_tokens, args.temperature, args.reasoning_effort)),
        ("consult-hard-bug", lambda: task_hard_bug(args.url, args.model, args.max_tokens, args.temperature, args.reasoning_effort)),
        ("consult-arch-constraints", lambda: task_arch_constraints(args.url, args.model, args.max_tokens, args.temperature, args.reasoning_effort)),
        ("consult-depth-32k-tool", lambda: task_depth_32k_tool(args.url, args.model, args.temperature, args.reasoning_effort)),
    ]

    results = []
    for tid, fn in runners:
        if only and tid not in only:
            continue
        print(f"  [{tid}] ", end="", flush=True)
        try:
            r = fn()
            m = r["metrics"]
            print(
                f"{'PASS' if r['pass_'] else 'FAIL'} "
                f"wall={m['wall_s']}s pp={m['prompt_tps']} tg={m['gen_tps']} "
                f"rc={m['reasoning_chars']} finish={m['finish_reason']}"
            )
        except Exception as e:
            r = dict(id=tid, pass_=False, error=str(e), metrics={})
            print(f"ERROR {e}")
        results.append(r)

    payload = dict(
        model=args.model,
        url=args.url,
        reasoning_effort=args.reasoning_effort,
        temperature=args.temperature,
        max_tokens=args.max_tokens,
        summary=dict(
            passed=sum(1 for r in results if r.get("pass_")),
            total=len(results),
        ),
        tasks=results,
    )
    Path(args.out).write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    print(f"=== CONSULT SUMMARY {args.model} effort={args.reasoning_effort}: {payload['summary']['passed']}/{payload['summary']['total']} -> {args.out}")


if __name__ == "__main__":
    main()

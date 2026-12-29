"""Fleet alias router: seat_for_model, AIWA occupant probe, forward_aiwa.

Inference routing is ONLY seat_for_model(model). No prompt classifiers.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from typing import Any

from aiohttp import ClientError, ClientTimeout, web

import interactive
import model_slots

log = logging.getLogger("guardian")

# Why: Ornith and Nemotron stay accepted so clients and a rollback keep routing to the clerk seat.
CLERK_ALIASES = frozenset({"maverick-qwen3-14b-v3", "maverick-qwen3-14b", "qwen4-35b-a3b", "ornith-1.5-35b-a3b", "nemotron-3.5-lightning-30b-a3b", "clerk"})
CONSULT_ALIASES = frozenset({"muse-glimmer-1.5", "qwen3.8-27b", "consult"})
LEGACY_MODEL_ALIASES = frozenset({"qwen3.6-35b", "qwen3-llama"})
GLM_ALIASES = frozenset({"local-llm", "qwen3-14b"}) | LEGACY_MODEL_ALIASES

SERVING_IDS = {
    "clerk": "maverick-qwen3-14b-v3",
    "consult": "muse-glimmer-1.5",
    "glm": "local-llm",
}

OCCUPANT_TTL_S = 2.0
OCCUPANT_TIMEOUT_S = 2.0
# A leading blank line closes any SSE event the cut interrupted.
SSE_PREEMPT_PREFIX = b"\n\ndata: "
SSE_EVENT_END = b"\n\n"
LOOPBACK_REMOTES = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})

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

# Llama-server metadata paths that stay GLM-only when the fleet router is on.
GLM_METADATA_GET_PATHS = frozenset({"/metrics", "/slots", "/health"})


def fleet_router_enabled() -> bool:
    """Read FLEET_ROUTER on each call so tests can toggle without reimport."""
    return os.environ.get("FLEET_ROUTER", "false").strip().lower() in {"true", "1", "yes"}


def aiwa_base() -> str:
    return os.environ.get("AIWA_BASE", "http://192.168.1.240:8080").rstrip("/")


def aiwa_proxy_loopback_only() -> bool:
    return os.environ.get("AIWA_PROXY_LOOPBACK_ONLY", "true").strip().lower() in {
        "true",
        "1",
        "yes",
    }


def is_loopback_remote(remote: str | None) -> bool:
    return (remote or "") in LOOPBACK_REMOTES


def seat_for_model(model: str | None, *, default_seat: str = "glm") -> str:
    """Map request model alias → seat. Empty/omitted model returns default_seat."""
    if not model or not str(model).strip():
        return default_seat
    m = str(model).strip().lower()
    if m in {a.lower() for a in GLM_ALIASES}:
        return "glm"
    if m in CLERK_ALIASES:
        return "clerk"
    if m in CONSULT_ALIASES:
        return "consult"
    return "cloud"


def fleet_default_seat() -> str:
    """Empty-model seat. Clerk only when FLEET_ROUTER is on."""
    if not fleet_router_enabled():
        return "glm"
    raw = os.environ.get("FLEET_DEFAULT_SEAT", "clerk").strip().lower()
    if raw in {"clerk", "glm"}:
        return raw
    return "clerk"


def parse_primary_model_id(payload: Any) -> str | None:
    """Mirror Board ModelsJson.ParsePrimaryModelId."""
    if not isinstance(payload, dict):
        return None
    for array_name, field in (
        ("data", "id"),
        ("models", "id"),
        ("models", "name"),
        ("models", "model"),
    ):
        arr = payload.get(array_name)
        if not isinstance(arr, list):
            continue
        for item in arr:
            if not isinstance(item, dict):
                continue
            value = item.get(field)
            if isinstance(value, str) and value.strip():
                return value.strip()
    root_id = payload.get("id")
    if isinstance(root_id, str) and root_id.strip():
        return root_id.strip()
    return None


def role_for_aiwa_model_id(model_id: str | None) -> str:
    """Map AIWA /v1/models primary id → clerk|consult|unknown."""
    if not model_id or not str(model_id).strip():
        return "unknown"
    m = str(model_id).strip().lower()
    if m == SERVING_IDS["clerk"] or "maverick-qwen3-14b" in m or "qwen4" in m or "ornith" in m or "nemotron" in m:
        return "clerk"
    if m == SERVING_IDS["consult"] or "muse-glimmer" in m or "glimmer" in m or "qwen" in m:
        return "consult"
    return "unknown"


def extract_model_from_body(body: bytes) -> str | None:
    if not body:
        return None
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    model = payload.get("model")
    if model is None:
        return None
    return str(model) if model != "" else ""


def rewrite_model_in_body(body: bytes, serving_id: str) -> bytes:
    try:
        payload = json.loads(body) if body else {}
    except (json.JSONDecodeError, UnicodeDecodeError):
        return body
    if not isinstance(payload, dict):
        return body
    payload["model"] = serving_id
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def guardian_error(
    message: str,
    code: str,
    status: int,
    *,
    extra: dict | None = None,
) -> web.Response:
    payload: dict[str, Any] = {
        "error": {"message": message, "type": code, "code": code},
        "message": message,
    }
    if extra:
        payload.update(extra)
    return web.json_response(payload, status=status)


def served_headers(seat: str, model_id: str | None) -> tuple[dict[str, str], str]:
    """Build the X-Guardian-* served-model-of-record headers for a response.

    model_id None → seat + request-id only, for guardian error responses where
    the seat resolved but nothing was served upstream (no Served-Model header).
    """
    request_id = str(uuid.uuid4())
    headers = {
        "X-Guardian-Seat": seat,
        "X-Guardian-Request-Id": request_id,
    }
    if model_id:
        headers["X-Guardian-Served-Model"] = model_id
    return headers, request_id


def llama_offline_response() -> web.Response:
    msg = "The local model is asleep (idle). Send a chat to wake it."
    return guardian_error(msg, "llama_offline", 503)


def seats_snapshot(
    *,
    occupant: str,
    model_id: str | None,
    reachable: bool,
    llama_up: bool,
    llama_target: str,
) -> dict[str, Any]:
    """Build the /__guardian/seats document (top-level keys aiwa/workbench).

    Pure — no I/O. Callers feed OccupantCache fields plus the in-process
    llama_up flag. An AIWA seat only counts when the occupant is a known
    fleet role; anything else collapses to unknown/unreachable so an
    unrecognized model id is never advertised as a loaded seat.
    """
    aiwa: dict[str, Any] = {
        "occupant": "unknown",
        "model_id": None,
        "reachable": False,
        "endpoint": aiwa_base(),
    }
    if reachable and occupant in {"clerk", "consult"}:
        aiwa.update(occupant=occupant, model_id=model_id, reachable=True)
    return {
        "aiwa": aiwa,
        "workbench": {
            "occupant": "glm",
            "model_id": SERVING_IDS["glm"] if llama_up else None,
            "llama_up": llama_up,
            "error_code": None if llama_up else "llama_offline",
            "endpoint": llama_target,
        },
    }


def aiwa_wrong_occupant_response(occupant: str, model_id: str | None, wanted: str) -> web.Response:
    shown = model_id or SERVING_IDS.get(occupant, occupant)
    msg = (
        f"AIWA occupant is {occupant} ({shown}); "
        f"{wanted} requires an operator swap."
    )
    return guardian_error(
        msg,
        "aiwa_wrong_occupant",
        409,
        extra={"occupant": occupant, "model_id": model_id},
    )


def is_glm_metadata_get(request: web.Request) -> bool:
    return request.method == "GET" and request.path in GLM_METADATA_GET_PATHS


def is_v1_models_get(request: web.Request) -> bool:
    return request.method == "GET" and request.path == "/v1/models"


def v1_models_payload(
    *,
    aiwa_model_id: str | None = None,
    aiwa_reachable: bool = False,
    llama_up: bool = False,
) -> dict[str, Any]:
    """Build an OpenAI-compatible GET /v1/models list without waking :8081."""
    ids: list[str] = ["clerk", "consult", SERVING_IDS["glm"]]
    if aiwa_reachable and aiwa_model_id and aiwa_model_id.strip():
        active_aiwa = aiwa_model_id.strip()
        if active_aiwa not in ids:
            ids.append(active_aiwa)
    _ = llama_up
    return {
        "object": "list",
        "data": [
            {
                "id": model_id,
                "object": "model",
                "created": 0,
                "owned_by": "llama-guardian",
            }
            for model_id in ids
        ],
    }


async def synthetic_v1_models_response(client, *, llama_up: bool = False) -> web.Response:
    """Serve synthetic OpenAI /v1/models from Guardian without touching :8081."""
    aiwa_model_id: str | None = None
    aiwa_reachable = False
    if client is not None:
        _occupant, aiwa_model_id, aiwa_reachable = await occupant_cache.get(client)
    return web.json_response(
        v1_models_payload(
            aiwa_model_id=aiwa_model_id,
            aiwa_reachable=aiwa_reachable,
            llama_up=llama_up,
        )
    )


def prepare_forward(request: web.Request, body: bytes, seat: str, *, interactive_caller: bool = False) -> tuple[bytes, dict]:
    """Body rewritten to the seat's serving id, plus the headers safe to pass upstream.

    An interactive caller's bearer token is a guardian credential and never goes to AIWA.
    """
    drop = {"content-length", "authorization"} if interactive_caller else {"content-length"}
    fwd_headers = {
        k: v for k, v in request.headers.items()
        if k.lower() not in HOP_BY_HOP and k.lower() not in drop
    }
    return rewrite_model_in_body(body, SERVING_IDS[seat]), fwd_headers


def seat_slot(seat: str, *, priority: int = interactive.PRIORITY_DEFAULT, holder: model_slots.Holder | None = None):
    """Async context manager serializing work on one seat's model; a no-op with the flag off.

    priority and holder only matter with slots active: interactive work goes first, and a holder lets
    interactive work take the slot over (GUARDIAN_INTERACTIVE_PREEMPT).
    """
    if not model_slots.slots_active():
        return model_slots.no_slot()
    slots = model_slots.get_slots()
    return slots.acquire(slots.model_id_for_seat(seat), priority=priority, holder=holder)


def preempted_response(seat: str) -> web.Response:
    resp = guardian_error(
        "This request was interrupted so an interactive chat could use the model. Retry shortly.",
        "preempted_by_interactive",
        503,
    )
    resp.headers["Retry-After"] = "5"
    resp.headers.update(served_headers(seat, None)[0])
    return resp


class OccupantCache:
    """HTTP GET AIWA /v1/models with 2s timeout and 2s TTL. No SSH."""

    def __init__(self) -> None:
        self.occupant: str = "unknown"
        self.model_id: str | None = None
        self.reachable: bool = False
        self._fetched_at: float = 0.0
        self._lock = asyncio.Lock()

    def invalidate(self) -> None:
        self._fetched_at = 0.0
        self.occupant = "unknown"
        self.model_id = None
        self.reachable = False

    async def get(self, client) -> tuple[str, str | None, bool]:
        now = time.time()
        if self._fetched_at and (now - self._fetched_at) < OCCUPANT_TTL_S:
            return self.occupant, self.model_id, self.reachable
        async with self._lock:
            now = time.time()
            if self._fetched_at and (now - self._fetched_at) < OCCUPANT_TTL_S:
                return self.occupant, self.model_id, self.reachable
            await self._refresh(client)
            return self.occupant, self.model_id, self.reachable

    async def _refresh(self, client) -> None:
        url = f"{aiwa_base()}/v1/models"
        try:
            async with client.get(url, timeout=ClientTimeout(total=OCCUPANT_TIMEOUT_S)) as resp:
                if resp.status < 200 or resp.status >= 300:
                    self.occupant = "unknown"
                    self.model_id = None
                    self.reachable = False
                    self._fetched_at = time.time()
                    return
                try:
                    payload = await resp.json(content_type=None)
                except (json.JSONDecodeError, ClientError, UnicodeDecodeError):
                    self.occupant = "unknown"
                    self.model_id = None
                    self.reachable = False
                    self._fetched_at = time.time()
                    return
                model_id = parse_primary_model_id(payload)
                role = role_for_aiwa_model_id(model_id)
                self.model_id = model_id
                self.occupant = role
                # Reachable but unparsed/unknown → still not proxyable.
                self.reachable = True
                self._fetched_at = time.time()
        except (ClientError, asyncio.TimeoutError, OSError):
            self.occupant = "unknown"
            self.model_id = None
            self.reachable = False
            self._fetched_at = time.time()


occupant_cache = OccupantCache()


async def forward_aiwa(
    request: web.Request,
    *,
    body: bytes,
    fwd_headers: dict,
    client,
    guardian,
    seat: str,
    holder: model_slots.Holder | None = None,
) -> web.StreamResponse:
    """Stream proxy to AIWA without GLM idle/lock/length-retry side effects.

    With a holder, an interactive take-over cancels the upstream call and this returns 503
    preempted_by_interactive (before headers) or ends the stream (after).
    """
    upstream_url = f"{aiwa_base()}{request.path_qs}"
    timeout = ClientTimeout(total=None, sock_connect=10, sock_read=600)
    now = time.time()
    guardian.last_aiwa_activity = now
    if seat == "consult":
        guardian.last_aiwa_consult_activity = now
    serving_id = SERVING_IDS[seat]
    served_hdrs, request_id = served_headers(seat, serving_id)
    box: dict[str, Any] = {"resp": None, "sse": False}

    async def proxy() -> web.StreamResponse:
        async with client.request(
            request.method, upstream_url, headers=fwd_headers, data=body, timeout=timeout
        ) as upstream_resp:
            resp = web.StreamResponse(
                status=upstream_resp.status,
                reason=upstream_resp.reason,
            )
            for k, v in upstream_resp.headers.items():
                if k.lower() not in HOP_BY_HOP:
                    resp.headers[k] = v
            resp.headers.update(served_hdrs)
            box["resp"] = resp
            box["sse"] = upstream_resp.headers.get("Content-Type", "").lower().startswith("text/event-stream")
            await resp.prepare(request)
            async for chunk in upstream_resp.content.iter_any():
                await resp.write(chunk)
            await resp.write_eof()
            if upstream_resp.status < 400:
                guardian.served.record(seat, serving_id, request_id)
            return resp

    try:
        resp, preempted = await model_slots.run_preemptible(proxy(), holder)
    except (ClientError, asyncio.TimeoutError) as e:
        log.warning(f"AIWA upstream error: {e}")
        started = box["resp"]
        if started is not None and started.prepared:
            # Headers are already sent: a second response is impossible, so just end this one.
            try:
                await started.write_eof()
            except Exception:  # noqa: BLE001 - client already gone
                pass
            return started
        resp = guardian_error(
            f"AIWA upstream error: {e}",
            "aiwa_unreachable",
            503,
        )
        err_hdrs, _ = served_headers(seat, None)
        resp.headers.update(err_hdrs)
        return resp
    if not preempted:
        return resp
    started = box["resp"]
    if started is None or not started.prepared:
        return preempted_response(seat)
    try:
        if box["sse"]:
            event = {"error": {"message": "Interrupted for an interactive chat; retry shortly.", "type": "preempted_by_interactive", "code": "preempted_by_interactive"}}
            await started.write(SSE_PREEMPT_PREFIX + json.dumps(event).encode() + SSE_EVENT_END)
        await started.write_eof()
    except Exception:  # noqa: BLE001 - client already gone
        pass
    return started


async def handle_aiwa_completion(
    request: web.Request,
    *,
    body: bytes,
    seat: str,
    client,
    guardian,
) -> web.StreamResponse:
    """Occupant check + optional rewrite + forward_aiwa for clerk/consult."""
    # Interactive bearer token unlocks remote access; consult remains clerk-only unless opted in.
    interactive_caller = interactive.is_interactive(request)
    priority = interactive.PRIORITY_INTERACTIVE if interactive_caller else interactive.PRIORITY_DEFAULT
    if interactive_caller and seat == "consult" and not interactive.allow_consult():
        log.info("interactive caller asked for consult; served as clerk")
        seat = "clerk"
    seat_hdrs, request_id = served_headers(seat, None)
    if aiwa_proxy_loopback_only() and not is_loopback_remote(request.remote) and not interactive_caller:
        resp = guardian_error(
            "AIWA reverse-proxy is loopback-only until Phase 3.",
            "aiwa_proxy_loopback_only",
            403,
        )
        resp.headers.update(seat_hdrs)
        return resp

    from qwen_approvals import qwen_approval_enabled  # local: keeps this module importable on its own

    if qwen_approval_enabled():
        import qwen_session  # local: qwen_session imports this module at load time

        return await qwen_session.handle_completion(
            request, body=body, seat=seat, client=client, guardian=guardian, interactive_caller=interactive_caller
        )

    occupant, model_id, reachable = await occupant_cache.get(client)
    if not reachable or occupant in {None, "", "unknown"}:
        resp = guardian_error(
            "AIWA is unreachable or occupant is unknown.",
            "aiwa_unreachable",
            503,
        )
        resp.headers.update(seat_hdrs)
        return resp
    effective_seat = seat
    if occupant != seat:
        if seat == "consult" and occupant == "clerk":
            # Consult swap is gated (Carter or a frontier model). A request
            # carrying X-Guardian-Gate: operator|frontier (or ?gate=) runs the
            # same operator swap /__guardian/swap performs; without it agents
            # asking for Qwen while clerk occupies get clerk, not a 409.
            gate = (
                request.headers.get("X-Guardian-Gate")
                or request.query.get("gate")
                or ""
            ).strip().lower()
            import aiwa_swap  # local: aiwa_swap imports fleet_router at module level

            # Consult auto-swap is policy, not an approval gate. A missing,
            # empty or unrecognized gate still selects the same no-approval
            # path used by /__guardian/swap. The swap lock and drain remain
            # authoritative; an unknown value is logged but does not downgrade.
            if gate and gate not in aiwa_swap.CONSULT_SWAP_GATES:
                log.info("consult_gate_ignored_unrecognized=%s", gate)
            log.info("consult_auto_swap_requested; gate=%s", gate or "none")
            swap_resp = await aiwa_swap.perform_swap("consult", client, gate=None)
            if swap_resp.status == 200:
                effective_seat = "consult"
            else:
                swap_resp.headers["X-Guardian-Seat"] = seat
                swap_resp.headers["X-Guardian-Request-Id"] = request_id
                return swap_resp
        else:
            resp = aiwa_wrong_occupant_response(occupant, model_id, seat)
            resp.headers.update(seat_hdrs)
            return resp

    body, fwd_headers = prepare_forward(
        request, body, effective_seat, interactive_caller=interactive_caller
    )
    holder = (
        model_slots.Holder("request", request_id, effective_seat, preemptible=effective_seat != "consult")
        if model_slots.slots_active()
        else None
    )
    async with seat_slot(effective_seat, priority=priority, holder=holder):
        if model_slots.slots_active():
            # A swap may have finished between the first check and getting the slot.
            occupant, model_id, reachable = await occupant_cache.get(client)
            if not reachable or occupant != effective_seat:
                resp = aiwa_wrong_occupant_response(occupant, model_id, effective_seat)
                resp.headers.update(seat_hdrs)
                return resp
        return await forward_aiwa(
            request,
            body=body,
            fwd_headers=fwd_headers,
            client=client,
            guardian=guardian,
            seat=effective_seat,
            holder=holder,
        )

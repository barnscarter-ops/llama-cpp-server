"""Unit tests for AIWA-hosted llama-guardian + remote Workbench seat daemon."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer

QUEUE_DIR = Path(__file__).resolve().parent
if str(QUEUE_DIR) not in sys.path:
    sys.path.insert(0, str(QUEUE_DIR))

import aiwa_swap


def _load_module(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, QUEUE_DIR / filename)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


class TestAiwaLocalSwap(IsolatedAsyncioTestCase):
    async def test_run_swap_local_uses_lxc_attach_not_ssh(self):
        captured = {}

        class FakeProc:
            returncode = 0

            async def communicate(self):
                return b"ok\n", b""

        async def fake_exec(*cmd, **kwargs):
            captured["cmd"] = list(cmd)
            return FakeProc()

        with patch.dict("os.environ", {"AIWA_SWAP_LOCAL": "true"}):
            with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
                rc, out = await aiwa_swap.run_swap_ssh("consult")

        self.assertEqual(rc, 0)
        self.assertEqual(captured["cmd"], ["lxc-attach", "-n", "210", "--", "/opt/llama/swap-qwen-consult.sh"])

    async def test_workboard_announce_optional_allows_missing_file(self):
        with patch.dict(
            "os.environ",
            {
                "FLEET_SWAP_OWNER": "true",
                "AIWA_SWAP_LOCAL": "true",
                "WORKBOARD_PATH": "/nonexistent/WORKBOARD.md",
                "WORKBOARD_ANNOUNCE_OPTIONAL": "true",
            },
        ):
            with patch.object(aiwa_swap, "run_swap_ssh", AsyncMock(return_value=(0, "ok"))):
                with patch.object(aiwa_swap, "wait_for_occupant", AsyncMock(return_value=True)):
                    resp = await aiwa_swap._swap_locked("clerk", object())
        self.assertEqual(resp.status, 200)


class TestWorkbenchSeatDaemon(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.seat_mod = _load_module("workbench_seat_daemon_test", "workbench-seat-daemon.py")
        self.state = self.seat_mod.SeatState()
        self.state.client = ClientSession()

    async def asyncTearDown(self):
        await self.state.client.close()

    async def test_seat_auth_rejects_missing_and_wrong_bearer(self):
        app = self.seat_mod.build_seat_app(self.state)
        with patch.dict("os.environ", {"WORKBENCH_SEAT_TOKEN": "top-secret-token"}):
            async with TestClient(TestServer(app)) as cli:
                r1 = await cli.get("/__seat/health")
                self.assertEqual(r1.status, 401)
                r2 = await cli.get("/__seat/health", headers={"Authorization": "Bearer wrong"})
                self.assertEqual(r2.status, 401)
                with patch.object(self.state, "is_llama_up", AsyncMock(return_value=False)):
                    with patch.object(self.seat_mod, "pm2_status_pid", return_value=("stopped", 0)):
                        r3 = await cli.get("/__seat/health", headers={"Authorization": "Bearer top-secret-token"})
                        self.assertEqual(r3.status, 200)
                        body = await r3.json()
                        self.assertFalse(body["llama_up"])
                        self.assertEqual(body["pm2_status"], "stopped")

    async def test_seat_wake_enforces_ram_gate(self):
        app = self.seat_mod.build_seat_app(self.state)
        low_ram = {"available_gb": 3.2, "min_free_gb": 8.0, "cold_start_allowed": False}
        with patch.dict("os.environ", {"WORKBENCH_SEAT_TOKEN": "tok"}):
            async with TestClient(TestServer(app)) as cli:
                with patch.object(self.state, "is_llama_up", AsyncMock(return_value=False)):
                    with patch.object(self.seat_mod, "pm2_status_pid", return_value=("stopped", 0)):
                        with patch.object(self.seat_mod, "ram_snapshot", return_value=low_ram):
                            resp = await cli.post(
                                "/__seat/wake",
                                json={"reason": "test"},
                                headers={"Authorization": "Bearer tok"},
                            )
                            self.assertEqual(resp.status, 503)
                            body = await resp.json()
                            self.assertEqual(body["code"], "ram_low")

    async def test_local_forwarder_proxies_to_aiwa(self):
        upstream = web.Application()

        async def mock_models(request):
            return web.json_response({"object": "list", "data": [{"id": "clerk"}]})

        upstream.router.add_get("/v1/models", mock_models)
        async with TestServer(upstream) as up_srv:
            up_url = f"http://{up_srv.host}:{up_srv.port}"
            fwd_app = self.seat_mod.build_local_forwarder_app(self.state, upstream_urls=[up_url])
            async with TestClient(TestServer(fwd_app)) as cli:
                resp = await cli.get("/v1/models")
                self.assertEqual(resp.status, 200)
                body = await resp.json()
                self.assertEqual(body["data"][0]["id"], "clerk")

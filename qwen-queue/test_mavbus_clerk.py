"""Exercise Clerk routing and failure paths without a live hub or GPU."""

import json
import time
import unittest
from unittest.mock import patch

import mavbus_clerk as clerk


class ClerkTests(unittest.TestCase):
    def setUp(self):
        self.worker = clerk.Worker(
            {"hub_url": "http://127.0.0.1:8790", "token": "hub-only"},
            "http://127.0.0.1:8080", ["mac"], ":memory:",
        )
        self.addCleanup(self.worker.db.close)
        self.task = dict(id="test-task", prompt="a", from_node="mac",
                         mode="readonly", created_at=time.time())
        self.headers = {"X-Guardian-Seat": "clerk",
                        "X-Guardian-Served-Model": clerk.MODEL,
                        "X-Guardian-Request-Id": "test-request"}
        self.body = {"model": clerk.MODEL, "choices": [
            {"finish_reason": "stop", "message": {"content": "OK"}}]}

    def test_pinned_route_and_replay(self):
        with patch.object(clerk, "request", return_value=(self.body, self.headers)) as call:
            result = self.worker.handle(self.task)
            self.assertEqual(json.loads(result["reply"])["answer"], "OK")
            self.assertEqual(self.worker.handle(self.task), result)
            with self.assertRaises(clerk.Rejected):
                self.worker.handle(dict(self.task, prompt="different"))
            call.assert_called_once()
            origin, path, body = call.call_args.args
            self.assertEqual(origin, ("127.0.0.1", 8080))
            self.assertEqual(path, "/v1/chat/completions")
            self.assertEqual(body["model"], "clerk")
            self.assertNotIn("token", call.call_args.kwargs)
            self.assertNotIn("tools", body)

    def test_reject_unsupported_input_before_inference(self):
        with patch.object(clerk, "request") as call:
            for update in (dict(mode="readwrite"), dict(from_node="other"),
                           dict(context={"model": "other"}), dict(prompt="x"*16385),
                           dict(created_at=0)):
                with self.subTest(update=list(update)), self.assertRaises(clerk.Rejected):
                    self.worker.handle(dict(self.task, **update))
            call.assert_not_called()

    def test_outage_does_not_retry_inference(self):
        with patch.object(clerk, "request", side_effect=TimeoutError) as call:
            result = self.worker.handle(self.task)
            self.assertEqual(result["status"], "error")
            self.assertEqual(self.worker.handle(self.task), result)
            call.assert_called_once()

    def test_reject_misdirected_or_unverified_response(self):
        for field in self.headers:
            headers = {**self.headers, field: "x"}
            with patch.object(clerk, "request", return_value=(self.body, headers)):
                with self.assertRaises(clerk.Rejected):
                    clerk.infer(self.worker.guardian, "text", 1)

    def test_no_public_destination(self):
        for url in ("http://8.8.8.8", "http://example.com", "http://127.0.0.1/other"):
            with self.assertRaises(ValueError):
                clerk.endpoint(url)

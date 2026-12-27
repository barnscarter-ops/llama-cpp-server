"""A dedicated read-only MavBus target for Guardian Clerk. Python 3.10+."""

import argparse
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import threading
import time
from contextlib import closing
from urllib.parse import urlsplit

NODE = "gpu-clerk"
MODEL = "qwen4-35b-a3b"
MAX_AGE = 75
POLL = f"/v1/workers/{NODE}"
HOME = Path.home() / ".mavbus"


class Rejected(Exception):
    """A safe failure reason for the caller."""


def endpoint(url):
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.path not in ("", "/") or parsed.username or parsed.query or parsed.fragment:
        raise ValueError("Expected a private HTTP origin")
    address = ipaddress.ip_address(parsed.hostname)
    if not (address.is_loopback or address in ipaddress.ip_network("100.64.0.0/10")
            or address in ipaddress.ip_network("192.168.0.0/16")
            or address in ipaddress.ip_network("10.0.0.0/8")
            or address in ipaddress.ip_network("172.16.0.0/12")):
        raise ValueError("Use a loopback, LAN or Tailscale address")
    return str(address), parsed.port or 80


def request(origin, path, payload=None, *, token=None, timeout=10):
    # Direct connection, no proxy environment or redirect handling.
    conn = http.client.HTTPConnection(*origin, timeout=timeout)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        body = json.dumps(payload).encode() if payload is not None else None
        conn.request("POST" if body else "GET", path, body, headers)
        response = conn.getresponse()
        if response.status != 200:
            raise Rejected(f"HTTP {response.status}")
        data = response.read(262145)
        if len(data) > 262144:
            raise Rejected("oversized response")
        return json.loads(data), response.headers
    finally:
        conn.close()


def infer(origin, prompt, timeout):
    payload = {
        "model": "clerk", "stream": False, "max_tokens": 512, "temperature": 0,
        "messages": [{"role": "user", "content": prompt}],
    }
    data, headers = request(origin, "/v1/chat/completions", payload, timeout=timeout)
    seat = headers.get("X-Guardian-Seat")
    model = headers.get("X-Guardian-Served-Model")
    rid = headers.get("X-Guardian-Request-Id", "")
    if seat != "clerk" or model != MODEL or not re.fullmatch(r"[a-zA-Z0-9_-]{8,80}", rid):
        raise Rejected("unverified Guardian route")
    if data.get("model") not in ("clerk", MODEL):
        raise Rejected("unexpected response model")
    choice = data["choices"][0]
    message = choice["message"]
    if choice.get("finish_reason") != "stop" or message.get("tool_calls"):
        raise Rejected("incomplete or non-text response")
    answer = message["content"]
    if not isinstance(answer, str) or not answer.strip() or len(answer) > 8192:
        raise Rejected("invalid answer")
    return {"answer": answer, "seat": seat, "model": model, "request_id": rid}


class Worker:
    def __init__(self, config, guardian, senders, state):
        self.hub = endpoint(config["hub_url"].rstrip("/"))
        self.token = config["token"]
        self.guardian = endpoint(guardian)
        self.senders = set(senders)
        self.db = sqlite3.connect(state)
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute("CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, digest TEXT, created REAL, result TEXT)")

    def bus(self, path, payload=None, timeout=10):
        return request(self.hub, path, payload, token=self.token, timeout=timeout)[0]

    def heartbeat(self):
        while True:
            try:
                self.bus("/v1/nodes/heartbeat", {
                    "node_id": NODE, "kind": "worker", "machine": socket.gethostname(),
                    "description": "Guardian Clerk only, supplied text, no tools or cloud fallback",
                    "capabilities": ["ask", "readonly", "clerk", "local-only"], "ttl_seconds": 60,
                })
            except Exception as exc:
                print("heartbeat failed", type(exc).__name__, flush=True)
            time.sleep(20)

    def handle(self, task):
        task_id = task["id"]
        prompt = task.get("prompt")
        if task.get("from_node") not in self.senders or task.get("mode") != "readonly":
            raise Rejected("sender or mode denied")
        if (task.get("context") or not isinstance(prompt, str)
                or not prompt.strip() or len(prompt.encode()) > 16384):
            raise Rejected("supply one text prompt up to 16 KiB")
        digest = hashlib.sha256(json.dumps([task["from_node"], prompt]).encode()).hexdigest()
        with self.db:
            # Reserve before inference, including across simultaneous worker starts.
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute("DELETE FROM receipts WHERE created < ?", (time.time() - 86400,))
            row = self.db.execute("SELECT digest, result FROM receipts WHERE id=?", (task_id,)).fetchone()
            if row:
                if row[0] != digest or not row[1]:
                    raise Rejected("conflicting or indeterminate replay")
                return json.loads(row[1])
            age = time.time() - float(task["created_at"])
            if not -5 <= age < MAX_AGE - 2:
                raise Rejected("stale task")
            self.db.execute("INSERT INTO receipts VALUES (?,?,?,NULL)", (task_id, digest, time.time()))
        start = time.monotonic()
        try:
            receipt = infer(self.guardian, prompt, min(60, MAX_AGE - age))
            receipt["elapsed_ms"] = round((time.monotonic() - start) * 1000)
            receipt["task_id"] = task_id
            result = {"status": "done", "reply": json.dumps(receipt, ensure_ascii=False)}
        except Rejected as exc:
            result = {"status": "error", "error": str(exc)}
        except Exception as exc:
            result = {"status": "error", "error": "Guardian unavailable or invalid: " + type(exc).__name__}
        with self.db:
            self.db.execute("UPDATE receipts SET result=? WHERE id=?", (json.dumps(result), task_id))
        return result

    def run(self):
        threading.Thread(target=self.heartbeat, daemon=True).start()
        while True:
            try:
                task = self.bus(POLL + "/poll?timeout=10", timeout=18).get("task")
                if not task:
                    continue
                task_id = task["id"]
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", task_id):
                    raise Rejected("invalid task id")
                try:
                    result = self.handle(task)
                except Rejected as exc:
                    result = {"status": "error", "error": str(exc)}
                for delay in (0, 1, 2):
                    time.sleep(delay)
                    try:
                        self.bus(f"{POLL}/tasks/{task_id}/complete", result, timeout=4)
                        with self.db:
                            self.db.execute("UPDATE receipts SET result=NULL WHERE id=?", (task_id,))
                        break
                    except (OSError, http.client.HTTPException, Rejected, ValueError):
                        if delay == 2:
                            raise
            except Exception as exc:
                print("bus error", type(exc).__name__, flush=True)
                time.sleep(3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--guardian", default="http://127.0.0.1:8080")
    parser.add_argument("--config", type=Path, default=HOME / "config.json")
    parser.add_argument("--state-dir", type=Path, default=HOME)
    parser.add_argument("--sender", action="append", required=True)
    args = parser.parse_args()
    os.umask(0o077)
    if args.config.stat().st_mode & 0o077:
        parser.error("Restrict the worker configuration to its owner")
    worker = Worker(json.loads(args.config.read_text()), args.guardian, args.sender,
                    args.state_dir / "gpu-clerk.sqlite")
    with closing(worker.db):
        worker.run()

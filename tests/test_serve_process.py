"""`main.py serve` as a real process: ports, ops endpoints, SIGTERM, bad configuration, logs.
Uses only local ports; no store is contacted."""
import json
import os
import signal
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def http(port, path, method="GET", data=None, headers=None):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()


class Server:
    def __init__(self, **env):
        self.api, self.ops = free_port(), free_port()
        self.env = {**{k: v for k, v in os.environ.items() if not k.startswith(("PART_FINDER_", "HTTP", "ALL_PROXY"))},
                    "LISTEN_ADDR": f"127.0.0.1:{self.api}", "METRICS_LISTEN_ADDR": f"127.0.0.1:{self.ops}",
                    "APP_VERSION": "9.9.9", "APP_COMMIT": "deadbee", **env}
        self.env = {k: v for k, v in self.env.items() if v is not None}

    def start(self, *command):
        self.proc = subprocess.Popen(command or [sys.executable, "main.py", "serve"], cwd=ROOT, env=self.env,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 15
        while time.time() < deadline:
            if self.proc.poll() is not None:
                raise AssertionError(f"server exited early: {self.proc.communicate()}")
            try:
                if http(self.ops, "/healthz")[0] == 200:
                    return self
            except OSError:
                time.sleep(0.1)
        self.stop()
        raise AssertionError("server did not start")

    def stop(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.communicate()


class ServeProcessTest(unittest.TestCase):
    def test_running_server(self):
        s = Server(API_KEY="topsecret-key").start()
        self.addCleanup(s.stop)
        key = {"X-API-Key": "topsecret-key"}
        status, headers, body = http(s.api, "/api/v1/lookup?q=not-a-part&token=abc", headers={**key, "X-Request-ID": "rid-7"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], "invalid_request")
        self.assertEqual((headers["x-app-version"], headers["x-app-commit"], headers["x-request-id"]), ("9.9.9", "deadbee", "rid-7"))
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(http(s.api, "/api/v1/lookup?q=x")[0], 401)
        # Ops endpoints are on the ops port only.
        for path in ("/healthz", "/readyz", "/metrics"):
            self.assertEqual(http(s.api, path)[0], 404, path)
        self.assertEqual(http(s.ops, "/healthz")[0], 200)
        self.assertEqual(http(s.ops, "/readyz")[0], 200)
        self.assertEqual(http(s.ops, "/api/v1/lookup?q=x")[0], 404)
        metrics = http(s.ops, "/metrics")[2].decode()
        self.assertIn('part_finder_http_requests_total{method="GET",route="/api/v1/lookup",status="400"}', metrics)
        self.assertIn("python_gc_objects_collected_total", metrics)  # default collectors (process_* too, on Linux)
        self.assertNotIn("token=abc", metrics)
        # 405 and 413 through the real stack
        status, headers, _ = http(s.api, "/api/v1/lookup", method="DELETE", headers=key)
        self.assertEqual((status, headers["allow"]), (405, "GET, POST"))
        # Only the headers are sent: the server answers 413 before reading a body it will not accept
        # (sending the whole body would race with the server closing the connection).
        with socket.create_connection(("127.0.0.1", s.api), timeout=5) as c:
            c.sendall(b"POST /api/v1/lookup HTTP/1.1\r\nHost: x\r\nX-API-Key: topsecret-key\r\n"
                      b"Content-Type: application/json\r\nContent-Length: 1048577\r\n\r\n")
            reply = b""
            while chunk := c.recv(4096):  # the reply says Connection: close
                reply += chunk
        self.assertTrue(reply.startswith(b"HTTP/1.1 413"), reply)
        self.assertIn(b"payload_too_large", reply)
        self.assertEqual(http(s.api, "/api/v1/lookup", method="POST", data=b'{"queries":[],"x":1}', headers=key)[0], 400)
        self.assertEqual(http(s.api, "/docs")[0], 404)
        self.proc_logs_are_json(s)

    def proc_logs_are_json(self, s):
        s.proc.send_signal(signal.SIGINT)
        out, err = s.proc.communicate(timeout=15)
        lines = out.splitlines()
        records = [json.loads(line) for line in lines]  # every line is one JSON object
        by_msg = {r["msg"]: r for r in records}
        self.assertEqual(by_msg["config"]["settings"]["API_KEY"], "set")
        self.assertEqual(by_msg["started"]["version"], "9.9.9")
        access = [r for r in records if r["msg"] == "http_request"]
        self.assertTrue(access)
        for r in access:
            self.assertEqual(set(r) & {"method", "route", "status", "duration_ms", "request_id"},
                             {"method", "route", "status", "duration_ms", "request_id"})
        self.assertTrue(any(r["logger"].startswith("uvicorn") for r in records))  # uvicorn's own logs, as JSON
        blob = out + err
        for secret in ("topsecret-key", "token=abc", "not-a-part&"):
            self.assertNotIn(secret, blob)
        self.assertEqual(err, "")
        self.assertEqual(s.proc.returncode, 0)

    def test_sigterm_flips_readyz_then_drains(self):
        s = Server(SHUTDOWN_TIMEOUT="10s").start()
        self.addCleanup(s.stop)
        t0 = time.time()
        s.proc.send_signal(signal.SIGTERM)
        deadline = time.time() + 3
        while time.time() < deadline and http(s.ops, "/readyz")[0] != 503:
            time.sleep(0.05)
        self.assertEqual(http(s.ops, "/readyz")[0], 503)
        self.assertLess(time.time() - t0, 2)                       # readyz 503 at once
        self.assertEqual(http(s.ops, "/healthz")[0], 200)          # still alive
        time.sleep(2)
        self.assertEqual(http(s.api, "/api/v1/lookup?q=x")[0], 400)  # still accepting during the grace period
        self.assertIsNone(s.proc.poll())
        s.proc.wait(timeout=15)
        self.assertGreaterEqual(time.time() - t0, 5)               # about 5 s of lame duck before it stops
        self.assertEqual(s.proc.returncode, 0)
        with self.assertRaises(OSError):
            http(s.api, "/api/v1/lookup?q=x")

    def test_shutdown_timeout_bounds_a_stuck_lookup(self):
        # The real server, with a lookup that blocks far longer than SHUTDOWN_TIMEOUT.
        script = ("import sys, time, server, serve; serve.DRAIN_DELAY = 0.2; "
                  "server.resolve = lambda q, *a, **k: (lambda _: time.sleep(60), q); "
                  "sys.argv = ['main.py', 'serve']; import main; main.main()")
        s = Server(SHUTDOWN_TIMEOUT="1s").start(sys.executable, "-c", script)
        self.addCleanup(s.stop)
        with socket.create_connection(("127.0.0.1", s.api), timeout=5) as c:
            c.sendall(b"GET /api/v1/lookup?q=x HTTP/1.1\r\nHost: x\r\n\r\n")
            time.sleep(0.5)
            t0 = time.time()
            s.proc.send_signal(signal.SIGTERM)
            out, _ = s.proc.communicate(timeout=15)
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(s.proc.returncode, 0)
        self.assertIn('"msg": "stopped"', out)  # logs are flushed before the exit

    def test_ops_listener_can_be_turned_off(self):
        s = Server(METRICS_LISTEN_ADDR="off")
        s.proc = subprocess.Popen([sys.executable, "main.py", "serve"], cwd=ROOT, env=s.env,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(s.stop)
        for _ in range(100):
            try:
                if http(s.api, "/nope")[0] == 404:
                    break
            except OSError:
                time.sleep(0.1)
        self.assertEqual(http(s.api, "/metrics")[0], 404)


class StartupFailureTest(unittest.TestCase):
    def run_serve(self, **env):
        e = {k: v for k, v in os.environ.items() if not k.startswith("PART_FINDER_")}
        e.update(env)
        return subprocess.run([sys.executable, "main.py", "serve"], cwd=ROOT, env=e, capture_output=True, text=True, timeout=30)

    def test_bad_config_lists_every_error_on_stderr_and_exits_1(self):
        r = self.run_serve(LISTEN_ADDR="x", LOG_LEVEL="loud", MAX_BATCH="0", PART_FINDER_API_KEY="k")
        self.assertEqual(r.returncode, 1)
        for needle in ("LISTEN_ADDR", "LOG_LEVEL", "MAX_BATCH", "PART_FINDER_API_KEY is no longer read; use API_KEY"):
            self.assertIn(needle, r.stderr)
        self.assertEqual(r.stdout, "")

    def test_main_port_in_use_exits_1(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            r = self.run_serve(LISTEN_ADDR=f"127.0.0.1:{busy.getsockname()[1]}", METRICS_LISTEN_ADDR=f"127.0.0.1:{free_port()}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot listen", r.stdout)

    def test_ops_port_in_use_exits_1(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            r = self.run_serve(LISTEN_ADDR=f"127.0.0.1:{free_port()}", METRICS_LISTEN_ADDR=f"127.0.0.1:{busy.getsockname()[1]}")
        self.assertEqual(r.returncode, 1)
        self.assertIn("cannot listen", r.stdout)

    def test_old_flags_are_gone(self):
        r = subprocess.run([sys.executable, "main.py", "serve", "--port", "1"], cwd=ROOT, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()

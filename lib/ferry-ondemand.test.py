#!/usr/bin/env python3
"""Issue #8: the local lanes start their MLX server on demand and stop it idle.

Run:  python3 lib/ferry-ondemand.test.py

The supervisor (front/ferry_local_ondemand.py) is exercised for real: it runs
as its own process on a free port, and the "MLX server" behind it is a tiny
stub named `mlx_vlm.server` (so the stale-server match sees the real name)
that loads in a fraction of a second, can be told to crash or hang at start,
streams SSE on request, and appends one line per start to a file.

Covered: probes never load the model, lazy start + reply, idle stop frees the
process, concurrent first requests share one start, a crashed or slow start
fails the request clearly (503) and the next request retries, an in-flight
stream blocks the idle stop, a client that drops mid-stream does not leak the
in-flight count, SIGKILL of the supervisor leaves no backend, a stale server
on the backend port is reaped, a foreign one is refused and left alone, and
SSE passes through incrementally. The last class pins the `ferry` wiring.
"""
import http.client
import json
import os
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SUPERVISOR = os.path.join(ROOT, "front", "ferry_local_ondemand.py")

FAKE = r'''#!/usr/bin/env python3
import json, os, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
port = int(sys.argv[sys.argv.index("--port") + 1])
with open(os.environ["FAKE_STARTS"], "a") as f:
    f.write("%d\n" % os.getpid())
mode = os.environ.get("FAKE_MODE", "")
if mode == "crash":
    sys.exit(3)
load = float(os.environ.get("FAKE_LOAD_SECS", "0.3"))
# FAKE_MODE=preload is how real mlx_vlm.server behaves: it binds and answers
# /v1/models at once, then loads the weights in the background; until they are
# resident /health says model_ready=false and chats get 503 model_loading.
# FAKE_MODE=nohealth is an older server: no /health route, bind after load.
preload = mode == "preload"
loaded_at = time.monotonic() + load
if not preload:
    time.sleep(load)
if mode == "hang":
    time.sleep(3600)
def ready():
    return time.monotonic() >= loaded_at
class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def send_json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        if self.path.startswith("/health"):
            if mode == "nohealth":
                return self.send_json(404, {"detail": "Not Found"})
            return self.send_json(200, {"status": "healthy", "model_ready": ready(), "preload_in_progress": not ready()})
        self.send_json(200, {"data": [{"id": "fake"}]})
    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
        if not ready():
            return self.send_json(503, {"detail": {"code": "model_loading", "message": "Startup preloading is in progress"}})
        if req.get("stream"):
            self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
            self.close_connection = True
            for i in range(int(req.get("chunks", 5))):
                try:
                    self.wfile.write(("data: {\"i\": %d, \"t\": %f}\n\n" % (i, time.time())).encode()); self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                time.sleep(float(req.get("gap", 0.3)))
            self.wfile.write(b"data: [DONE]\n\n"); self.wfile.flush()
            return
        b = json.dumps({"pid": os.getpid(), "echo": req.get("messages")}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256  # like uvicorn's backlog, not socketserver's 5

    def server_bind(self):
        # Skip HTTPServer's getfqdn: on a macOS CI runner it waits on mDNS
        # for 70 s, longer than the supervisor's readiness window here.
        import socketserver
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
Server(("127.0.0.1", port), H).serve_forever()
'''


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers kill(0); ps says Z
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def wait_for(pred, timeout, step=0.05):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return pred()


class Harness(unittest.TestCase):
    idle = 1.5
    start_timeout = 5
    fake_env = {}

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ferry-ondemand-")
        self.bin = os.path.join(self.tmp, "mlx_vlm.server")
        with open(self.bin, "w") as f:
            f.write(FAKE)
        os.chmod(self.bin, 0o755)
        self.starts = os.path.join(self.tmp, "starts")
        open(self.starts, "w").close()
        self.port = free_port()
        self.bport = free_port()
        self.extra = []

    def launch(self, **env_over):
        env = dict(os.environ, FAKE_STARTS=self.starts, **self.fake_env)
        env.update(env_over)
        self.log = open(os.path.join(self.tmp, "sup.log"), "w")
        self.sup = subprocess.Popen(
            [sys.executable, SUPERVISOR, "--port", str(self.port), "--backend-port", str(self.bport),
             "--idle-secs", str(self.idle), "--start-timeout", str(self.start_timeout),
             "--model-id", "lmstudio-community/Inkling-2-Mini-MLX-4bit",
             "--backend-log", os.path.join(self.tmp, "backend.log"),
             "--", self.bin, "--model", "x", "--host", "127.0.0.1", "--port", str(self.bport)],
            stdout=self.log, stderr=subprocess.STDOUT, env=env)
        if not wait_for(lambda: self._listening(self.port), 10):
            self.log.flush()
            with open(os.path.join(self.tmp, "sup.log")) as f:
                self.fail("supervisor never listened on :%d (alive=%s); its log:\n%s"
                          % (self.port, self.sup.poll() is None, f.read()))

    def tearDown(self):
        if getattr(self, "sup", None) and self.sup.poll() is None:
            self.sup.terminate()
            try:
                self.sup.wait(10)
            except subprocess.TimeoutExpired:
                self.sup.kill()
        for p in self.start_pids() + self.extra:
            if alive(p):
                os.kill(p, signal.SIGKILL)
        if getattr(self, "log", None):
            self.log.close()

    def _listening(self, port):
        with socket.socket() as s:
            s.settimeout(0.2)
            return s.connect_ex(("127.0.0.1", port)) == 0

    def start_pids(self):
        with open(self.starts) as f:
            return [int(x) for x in f.read().split()]

    def sup_log(self):
        with open(os.path.join(self.tmp, "sup.log")) as f:
            return f.read()

    def req(self, method, path, body=None, timeout=30):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
        r = c.getresponse()
        out = (r.status, r.read())
        c.close()
        return out

    def status(self):
        return json.loads(self.req("GET", "/ferry/local")[1])

    def chat(self, **kw):
        body = {"model": "local-orch", "messages": [{"role": "user", "content": "hi"}]}
        body.update(kw)
        return self.req("POST", "/v1/chat/completions", body)


class TestLifecycle(Harness):
    def test_probes_never_start_the_model(self):
        self.launch()
        for path in ("/v1/models", "/models", "/health", "/health/liveliness", "/ferry/local"):
            code, body = self.req("GET", path)
            self.assertEqual(code, 200, path)
        models = json.loads(self.req("GET", "/v1/models")[1])
        self.assertEqual(models["data"][0]["id"], "lmstudio-community/Inkling-2-Mini-MLX-4bit")
        time.sleep(0.5)
        self.assertEqual(self.start_pids(), [])
        self.assertEqual(self.status()["state"], "stopped")

    def test_first_request_starts_serves_then_idle_stops(self):
        self.launch()
        code, body = self.chat()
        self.assertEqual(code, 200, body)
        pid = json.loads(body)["pid"]
        self.assertEqual(self.start_pids(), [pid])
        st = self.status()
        self.assertEqual((st["state"], st["backend_pid"], st["inflight"]), ("ready", pid, 0))
        self.assertTrue(alive(pid))
        # Probes during idle do not reset the clock.
        t0 = time.monotonic()
        stopped = wait_for(lambda: (self.req("GET", "/v1/models"), self.status()["state"] == "stopped")[1],
                           self.idle + 5, step=0.2)
        self.assertTrue(stopped, self.sup_log())
        self.assertLess(time.monotonic() - t0, self.idle + 4)
        self.assertTrue(wait_for(lambda: not alive(pid), 5), "backend still alive after idle stop")
        self.assertFalse(self._listening(self.bport))
        # And it comes back on the next request.
        code, body = self.chat()
        self.assertEqual(code, 200)
        self.assertEqual(len(self.start_pids()), 2)

    def test_concurrent_first_requests_share_one_start(self):
        self.fake_env = {"FAKE_LOAD_SECS": "1.0"}
        self.launch()
        results = []
        # 32 > socketserver's default backlog of 5, so a burst also proves the
        # supervisor accepts a front door's worth of simultaneous connections.
        ts = [threading.Thread(target=lambda: results.append(self.chat())) for _ in range(32)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(30)
        self.assertEqual([c for c, _ in results], [200] * 32)
        self.assertEqual(len(self.start_pids()), 1)
        self.assertEqual(len({json.loads(b)["pid"] for _, b in results}), 1)

    def test_first_request_waits_for_weights_not_just_the_socket(self):
        # Real mlx_vlm.server answers /v1/models before its weights load; a
        # supervisor that trusts that forwards the first chat into a 503
        # model_loading (seen live against Inkling on 2026-12-03).
        self.fake_env = {"FAKE_MODE": "preload", "FAKE_LOAD_SECS": "2.0"}
        self.launch()
        code, body = self.chat()
        self.assertEqual(code, 200, body)
        self.assertEqual(len(self.start_pids()), 1)

    def test_server_without_health_route_falls_back_to_models(self):
        self.fake_env = {"FAKE_MODE": "nohealth", "FAKE_LOAD_SECS": "0.5"}
        self.launch()
        code, body = self.chat()
        self.assertEqual(code, 200, body)

    def test_request_during_idle_shutdown_gets_a_fresh_start(self):
        self.launch()
        self.assertEqual(self.chat()[0], 200)
        first = self.start_pids()[0]
        self.assertTrue(wait_for(lambda: self.status()["state"] in ("stopping", "stopped"), self.idle + 5, 0.02))
        code, body = self.chat()
        self.assertEqual(code, 200, body)
        self.assertNotEqual(json.loads(body)["pid"], first)
        self.assertFalse(alive(first))


class TestFailures(Harness):
    def test_a_crashed_start_fails_clearly_and_the_next_request_retries(self):
        self.launch(FAKE_MODE="crash")
        t0 = time.monotonic()
        code, body = self.chat()
        self.assertEqual(code, 503, body)
        self.assertLess(time.monotonic() - t0, 4)
        err = json.loads(body)["error"]
        self.assertEqual(err["type"], "local_backend_unavailable")
        self.assertIn("exited during start", err["message"])
        time.sleep(2)
        self.assertEqual(self.chat()[0], 503)
        self.assertEqual(len(self.start_pids()), 2)

    def test_a_slow_start_times_out_and_the_backend_is_killed(self):
        self.start_timeout = 1.5
        self.launch(FAKE_MODE="hang")
        code, body = self.chat()
        self.assertEqual(code, 503, body)
        self.assertIn("not ready after", json.loads(body)["error"]["message"])
        pid = self.start_pids()[0]
        self.assertTrue(wait_for(lambda: not alive(pid), 5), "hung backend survived the timeout")
        self.assertEqual(self.status()["state"], "stopped")

    def test_foreign_port_holder_is_refused_not_killed(self):
        # A bare listener, not `python -m http.server`: that one resolves the
        # host name before it listens, 70 s on a macOS CI runner.
        stranger = subprocess.Popen(
            [sys.executable, "-c",
             "import socket, sys, time\n"
             "s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
             "s.bind(('127.0.0.1', int(sys.argv[1]))); s.listen(16); time.sleep(3600)",
             str(self.bport)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.extra.append(stranger.pid)
        self.assertTrue(wait_for(lambda: self._listening(self.bport), 10))
        self.launch()
        code, body = self.chat()
        self.assertEqual(code, 503)
        self.assertIn("held by another program", json.loads(body)["error"]["message"])
        self.assertIsNone(stranger.poll(), "the supervisor killed a foreign process")
        self.assertEqual(self.start_pids(), [])

    def test_a_stale_server_on_the_backend_port_is_reaped(self):
        env = dict(os.environ, FAKE_STARTS=os.path.join(self.tmp, "stale-starts"))
        stale = subprocess.Popen([self.bin, "--model", "x", "--host", "127.0.0.1", "--port", str(self.bport)], env=env)
        self.extra.append(stale.pid)
        self.assertTrue(wait_for(lambda: self._listening(self.bport), 10))
        self.launch()
        code, body = self.chat()
        self.assertEqual(code, 200, body)
        self.assertTrue(wait_for(lambda: stale.poll() is not None, 5), "stale server not reaped")
        self.assertIn("reaping a stale backend", self.sup_log())


class TestInFlightAndOrphans(Harness):
    def _stream(self, chunks, gap, drop_after=None):
        s = socket.create_connection(("127.0.0.1", self.port), timeout=30)
        body = json.dumps({"model": "local-orch", "stream": True, "chunks": chunks, "gap": gap}).encode()
        s.sendall(b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Type: application/json\r\n"
                  b"Content-Length: %d\r\n\r\n%s" % (len(body), body))
        got, stamps = b"", []
        while True:
            d = s.recv(65536)
            if not d:
                break
            got += d
            stamps.append((time.time(), got.count(b"data: {")))
            if drop_after is not None and got.count(b"data: {") >= drop_after:
                s.close()
                return got, stamps
            if b"[DONE]" in got:
                break
        s.close()
        return got, stamps

    def test_an_inflight_stream_blocks_the_idle_stop(self):
        self.launch()
        # 8 chunks x 0.4s = 3.2s of streaming, longer than the 1.5s idle timeout.
        got, _ = self._stream(8, 0.4)
        self.assertIn(b"[DONE]", got)
        self.assertEqual(got.count(b"data: {"), 8)
        self.assertEqual(len(self.start_pids()), 1)
        self.assertIn(self.status()["state"], ("ready",))

    def test_sse_passes_through_incrementally(self):
        self.launch()
        self.chat()  # warm, so start time does not blur the timing
        _, stamps = self._stream(4, 0.5)
        first_seen = next(t for t, n in stamps if n >= 1)
        last_seen = next(t for t, n in stamps if n >= 4)
        self.assertGreater(last_seen - first_seen, 1.2, "chunks were buffered, not streamed")

    def test_a_client_dropping_mid_stream_does_not_leak_inflight(self):
        self.launch()
        self._stream(50, 0.2, drop_after=2)
        self.assertTrue(wait_for(lambda: self.status()["inflight"] == 0, 5), self.status())
        pid = self.start_pids()[0]
        self.assertTrue(wait_for(lambda: self.status()["state"] == "stopped", self.idle + 6, 0.2), self.sup_log())
        self.assertTrue(wait_for(lambda: not alive(pid), 5))

    def test_sigkill_of_the_supervisor_leaves_no_backend(self):
        self.launch()
        self.assertEqual(self.chat()[0], 200)
        pid = self.start_pids()[0]
        guard = self.status()["guard_pid"]
        self.assertTrue(alive(pid) and alive(guard))
        self.sup.kill()
        self.sup.wait(5)
        self.assertTrue(wait_for(lambda: not alive(pid), 20), "backend orphaned after SIGKILL")
        self.assertTrue(wait_for(lambda: not alive(guard), 20), "guard orphaned after SIGKILL")
        self.assertFalse(self._listening(self.bport))

    def test_sigterm_of_the_supervisor_stops_the_backend(self):
        self.launch()
        self.assertEqual(self.chat()[0], 200)
        pid = self.start_pids()[0]
        self.sup.terminate()
        self.assertEqual(self.sup.wait(20), 0)
        self.assertFalse(alive(pid))


def read(rel):
    with open(os.path.join(ROOT, rel)) as f:
        return f.read()


def fn(src, name):
    m = re.search(r"^%s\(\) \{\n.*?^\}$" % re.escape(name), src, re.S | re.M)
    assert m, "%s not found" % name
    return m.group(0)


class TestFerryWiring(unittest.TestCase):
    """The built ferry: `ferry up` no longer loads the model up front."""

    @classmethod
    def setUpClass(cls):
        cls.ferry = read("ferry")
        cls.up = fn(cls.ferry, "cmd_up")
        cls.down = fn(cls.ferry, "cmd_down")

    def test_cmd_up_never_launches_mlx_directly(self):
        self.assertNotIn("_ferry_launch_mlx ", self.up)
        self.assertNotIn("nohup mlx_vlm.server", self.ferry)
        self.assertEqual(self.up.count("_ferry_launch_local_ondemand "), 2)  # stack + local-only

    def test_the_supervisor_fronts_the_route_config_port(self):
        launch = fn(self.ferry, "_ferry_launch_local_ondemand")
        self.assertIn("ferry_local_ondemand.py", launch)
        self.assertIn('--backend-port "$backend_port"', launch)
        self.assertIn("--idle-secs", launch)
        self.assertIn("--start-timeout", launch)
        self.assertIn('--port "$backend_port"', launch)  # the mlx server binds the INTERNAL port
        self.assertRegex(self.up, r'_ferry_launch_local_ondemand "local-orch" "\$LOCAL_ORCH_PORT"')

    def test_core_defaults(self):
        script = "HOME=/h\n" + "\n".join(
            l for l in read("lib/ferry-core.zsh").splitlines()
            if re.match(r"^(LOCAL_ORCH_BACKEND_PORT|LOCAL_IDLE_SECS|LOCAL_START_TIMEOUT)=", l))
        script += '\nprint -r -- "$LOCAL_ORCH_BACKEND_PORT $LOCAL_IDLE_SECS $LOCAL_START_TIMEOUT"'
        r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True,
                           env={"PATH": os.environ["PATH"]})
        self.assertEqual(r.stdout.split(), ["8093", "300", "600"])
        r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True,
                           env={"PATH": os.environ["PATH"], "FERRY_LOCAL_IDLE_SECS": "60"})
        self.assertEqual(r.stdout.split()[1], "60")

    def test_secrets_env_sets_the_idle_and_start_bounds(self):
        # README and the v1.56.0 notes say both knobs may go in
        # ~/.config/ferry/secrets.env; core sources that file, so the bounds
        # must be resolved after it, not before.
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".config", "ferry"))
            with open(os.path.join(home, ".config", "ferry", "secrets.env"), "w") as f:
                f.write("FERRY_LOCAL_IDLE_SECS=42\nFERRY_LOCAL_START_TIMEOUT=77\n")
            script = 'source "%s" >/dev/null 2>&1; print -r -- "$LOCAL_IDLE_SECS $LOCAL_START_TIMEOUT"' % (
                os.path.join(ROOT, "lib", "ferry-core.zsh"))
            r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True,
                               env={"PATH": os.environ["PATH"], "HOME": home})
            self.assertEqual(r.stdout.split(), ["42", "77"], r.stderr)
            # no secrets file, no env: the defaults
            os.remove(os.path.join(home, ".config", "ferry", "secrets.env"))
            r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True,
                               env={"PATH": os.environ["PATH"], "HOME": home})
            self.assertEqual(r.stdout.split(), ["300", "600"], r.stderr)

    def test_down_stops_the_supervisor_before_the_backend(self):
        self.assertIn('pkill -f "ferry-local-ondemand-marker"', self.down)
        self.assertLess(self.down.index("ferry-local-ondemand-marker"), self.down.index("pkill -f mlx_vlm.server"))

    def test_route_config_is_unchanged(self):
        # No provider or model change: both lanes still point at :8092.
        tpl = read("litellm-route-example.yaml")
        for lane in ("local-orch", "local-sub"):
            block = tpl.split("- model_name: %s\n" % lane, 1)[1].split("model_info", 1)[0]
            self.assertIn("model: openai/lmstudio-community/Inkling-2-Mini-MLX-4bit", block)
            self.assertIn("api_base: http://127.0.0.1:8092/v1", block)


if __name__ == "__main__":
    unittest.main(verbosity=2)

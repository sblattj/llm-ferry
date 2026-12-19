#!/usr/bin/env python3
"""The memory guard several local models share (front/ferry_local_ondemand.py).

Run:  python3 lib/ferry-local-models.test.py

Two real supervisors run on free high ports, each with its own stub
`mlx_vlm.server` (the FAKE from lib/ferry-ondemand.test.py) and its own starts
file, and both point --ram-guard-dir at one tmp dir. The budget fits one model
unless a test says otherwise; the guard keeps at most one model resident even
when the budget fits both. Idle stops are set far out (300 s) so only the
guard can unload a model here; a reaper unload would make these pass with a
broken guard.

Covered: (a) a request to B unloads idle A and B serves; (b) A busy streaming
means B gets a 503 that says "one local model at a time" and A is untouched,
with a budget that fits one and with one that fits both; (c) a budget that
fits both still unloads idle A before B loads; (d) a dead supervisor's stale entry is ignored and
removed; (e) without --ram-guard-dir no file is written, /ferry/local has no
guard keys and POST /ferry/local/unload is proxied as in v1.60.0; (f)
concurrent first requests to A and B never leave both loaded, whatever the
budget; (g) a model larger than the budget on its own still fails.
"""
import glob
import http.client
import importlib.util
import json
import os
import shutil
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

_spec = importlib.util.spec_from_file_location(
    "ferry_ondemand_test", os.path.join(ROOT, "lib", "ferry-ondemand.test.py"))
_od = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_od)
FAKE, free_port, alive, wait_for = _od.FAKE, _od.free_port, _od.alive, _od.wait_for


def listening(port):
    with socket.socket() as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


class Sup:
    """One supervisor with its own fake server and starts file."""

    def __init__(self, tmp, name, gb=None, budget=None, guard_dir=None, idle=300, env=None):
        self.name = name
        self.dir = os.path.join(tmp, name)
        os.makedirs(self.dir)
        self.bin = os.path.join(self.dir, "mlx_vlm.server")
        with open(self.bin, "w") as f:
            f.write(FAKE)
        os.chmod(self.bin, 0o755)
        self.starts = os.path.join(self.dir, "starts")
        open(self.starts, "w").close()
        self.port, self.bport = free_port(), free_port()
        args = [sys.executable, SUPERVISOR, "--port", str(self.port), "--backend-port", str(self.bport),
                "--idle-secs", str(idle), "--start-timeout", "10", "--model-id", "model-" + name,
                "--backend-log", os.path.join(self.dir, "backend.log")]
        if guard_dir:
            args += ["--name", name, "--ram-guard-dir", guard_dir,
                     "--ram-gb", str(gb), "--ram-budget-gb", str(budget)]
        args += ["--", self.bin, "--model", "x", "--host", "127.0.0.1", "--port", str(self.bport)]
        e = dict(os.environ, FAKE_STARTS=self.starts)
        e.update(env or {})
        self.logf = open(os.path.join(self.dir, "sup.log"), "w")
        self.proc = subprocess.Popen(args, stdout=self.logf, stderr=subprocess.STDOUT, env=e)
        if not wait_for(lambda: listening(self.port), 10):
            raise AssertionError("supervisor %s never listened; log:\n%s" % (name, self.log()))

    def log(self):
        self.logf.flush()
        with open(os.path.join(self.dir, "sup.log")) as f:
            return f.read()

    def pids(self):
        with open(self.starts) as f:
            return [int(x) for x in f.read().split()]

    def live_pids(self):
        return [p for p in self.pids() if alive(p)]

    def req(self, method, path, body=None, timeout=30):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=timeout)
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
        r = c.getresponse()
        out = (r.status, r.read())
        c.close()
        return out

    def chat(self, **kw):
        body = {"model": "local-" + self.name, "messages": [{"role": "user", "content": "hi"}]}
        body.update(kw)
        return self.req("POST", "/v1/chat/completions", body)

    def status(self):
        return json.loads(self.req("GET", "/ferry/local")[1])

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        for p in self.pids():
            if alive(p):
                os.kill(p, signal.SIGKILL)
        self.logf.close()


class GuardHarness(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ferry-local-models-")
        self.guard = os.path.join(self.tmp, "guard")
        self.sups = []

    def tearDown(self):
        for s in self.sups:
            s.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def sup(self, name, gb=20, budget=30, **kw):
        s = Sup(self.tmp, name, gb, budget, self.guard, **kw)
        self.sups.append(s)
        return s

    def entry(self, name):
        p = os.path.join(self.guard, name + ".json")
        if not os.path.exists(p):
            return None
        with open(p) as f:
            return json.load(f)


class TestGuard(GuardHarness):
    def test_a_request_to_b_unloads_idle_a_and_b_serves(self):
        a, b = self.sup("a"), self.sup("b")
        self.assertEqual(a.chat()[0], 200)
        apid = a.pids()[0]
        self.assertEqual(self.entry("a")["supervisor_pid"], a.proc.pid)
        code, body = b.chat()
        self.assertEqual(code, 200, body)
        self.assertTrue(wait_for(lambda: not alive(apid), 5), "A's backend still alive")
        st = a.status()
        self.assertEqual((st["state"], st["stops"]), ("stopped", 1))
        self.assertIsNone(self.entry("a"))
        self.assertEqual(self.entry("b")["gb"], 20)
        self.assertEqual(len(b.live_pids()), 1)
        self.assertIn("unloaded idle a", b.log())

    def test_a_busy_model_is_never_unloaded(self):
        self.check_busy_a_refuses_b(budget=30)

    def test_a_busy_model_refuses_b_even_when_the_budget_fits_both(self):
        self.check_busy_a_refuses_b(budget=100)

    def check_busy_a_refuses_b(self, budget):
        a, b = self.sup("a", budget=budget), self.sup("b", budget=budget)
        out = {}
        t = threading.Thread(target=lambda: out.update(r=a.chat(stream=True, chunks=12, gap=0.3)))
        t.start()
        self.assertTrue(wait_for(lambda: a.status()["inflight"] == 1, 10), a.log())
        apid = a.pids()[0]
        code, body = b.chat()
        self.assertEqual(code, 503, body)
        msg = json.loads(body)["error"]["message"]
        self.assertIn("memory guard", msg)
        self.assertIn("memory guard: one local model at a time; a is busy", msg)
        self.assertEqual(b.pids(), [], "B started a backend while A was loaded")
        self.assertTrue(alive(apid))
        self.assertEqual(a.status()["state"], "ready")
        self.assertIsNotNone(self.entry("a"))
        self.assertIsNone(self.entry("b"))
        t.join(30)
        self.assertEqual(out["r"][0], 200)
        self.assertIn(b"[DONE]", out["r"][1])
        self.assertEqual(a.pids(), [apid])

    def test_a_broken_guard_dir_fails_the_start_and_does_not_hang(self):
        # An OSError in the guard (here the dir is a plain file) must end the
        # start as a 503, not leave the lane stuck in "starting".
        os.makedirs(self.tmp, exist_ok=True)
        with open(self.guard, "w") as f:
            f.write("not a dir")
        a = self.sup("a")
        code, body = a.chat()
        self.assertEqual(code, 503, body)
        self.assertIn("memory guard: ", json.loads(body)["error"]["message"])
        self.assertEqual(a.pids(), [], "A started a backend without the guard")
        self.assertEqual(a.status()["state"], "stopped")

    def test_a_budget_that_fits_both_still_loads_only_one(self):
        a, b = self.sup("a", budget=50), self.sup("b", budget=50)
        self.assertEqual(a.chat()[0], 200)
        apid = a.pids()[0]
        code, body = b.chat()
        self.assertEqual(code, 200, body)
        self.assertTrue(wait_for(lambda: not alive(apid), 5), "A's backend still alive")
        self.assertEqual((len(a.live_pids()), len(b.live_pids())), (0, 1))
        self.assertEqual((a.status()["state"], b.status()["state"]), ("stopped", "ready"))
        self.assertEqual(sorted(os.path.basename(p) for p in glob.glob(os.path.join(self.guard, "*.json"))),
                         ["b.json"])
        self.assertIn("unloaded idle a", b.log())

    def test_a_model_larger_than_the_budget_fails_on_its_own(self):
        a = self.sup("a", gb=40, budget=30)
        code, body = a.chat()
        self.assertEqual(code, 503, body)
        self.assertIn("memory guard: a needs 40 GB, more than the budget 30 GB",
                      json.loads(body)["error"]["message"])
        self.assertEqual(a.pids(), [])
        self.assertIsNone(self.entry("a"))

    def test_a_hyphenated_name_gets_its_own_entry(self):
        a, b = self.sup("inkling-mini", budget=100), self.sup("b", budget=100)
        self.assertEqual(a.chat()[0], 200)
        self.assertEqual(self.entry("inkling-mini")["name"], "inkling-mini")
        self.assertEqual(b.chat()[0], 200)
        self.assertIsNone(self.entry("inkling-mini"))
        self.assertIn("unloaded idle inkling-mini", b.log())

    def test_a_dead_supervisors_entry_is_ignored_and_removed(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        os.makedirs(self.guard)
        ghost = os.path.join(self.guard, "ghost.json")
        with open(ghost, "w") as f:
            json.dump({"name": "ghost", "supervisor_pid": dead.pid, "port": 1, "gb": 100, "since": 0}, f)
        a = self.sup("a")
        code, body = a.chat()
        self.assertEqual(code, 200, body)
        self.assertFalse(os.path.exists(ghost))
        self.assertIn("dropping a stale entry ghost.json", a.log())

    def test_status_carries_the_guard_and_stops_remove_the_entry(self):
        a = self.sup("a", idle=1.0)
        st = a.status()
        self.assertEqual((st["name"], st["ram_gb"], st["ram_budget_gb"]), ("a", 20, 30))
        self.assertEqual(a.chat()[0], 200)
        self.assertIsNotNone(self.entry("a"))
        self.assertTrue(wait_for(lambda: a.status()["state"] == "stopped", 8, 0.2), a.log())
        self.assertIsNone(self.entry("a"))
        # unload of a model that is not loaded: refused, nothing changes
        code, body = a.req("POST", "/ferry/local/unload")
        self.assertEqual((code, json.loads(body)), (409, {"unloaded": False, "inflight": 0}))
        self.assertEqual(len(a.pids()), 1)

    def test_concurrent_first_requests_never_leave_both_loaded(self):
        self.check_concurrent_first_requests(budget=30)

    def test_concurrent_first_requests_never_leave_both_loaded_with_a_large_budget(self):
        self.check_concurrent_first_requests(budget=100)

    def check_concurrent_first_requests(self, budget):
        env = {"FAKE_LOAD_SECS": "1.0"}
        a, b = self.sup("a", budget=budget, env=env), self.sup("b", budget=budget, env=env)
        both = []
        stop = threading.Event()

        def sample():
            while not stop.is_set():
                la, lb = a.live_pids(), b.live_pids()
                if la and lb:
                    both.append((la, lb))
                time.sleep(0.02)

        sampler = threading.Thread(target=sample)
        sampler.start()
        results = []
        try:
            for _ in range(3):
                ts = [threading.Thread(target=lambda s=s: results.append(s.chat())) for s in (a, b, a, b)]
                for t in ts:
                    t.start()
                for t in ts:
                    t.join(60)
        finally:
            stop.set()
            sampler.join()
        self.assertEqual(both, [], "both models were loaded at once")
        self.assertEqual(len(results), 12)
        for code, body in results:
            self.assertTrue(code == 200 or (code == 503 and b"memory guard" in body), (code, body))
        self.assertGreaterEqual(sum(1 for c, _ in results if c == 200), 1)
        self.assertLessEqual(len(glob.glob(os.path.join(self.guard, "*.json"))), 1)


class TestNoGuard(unittest.TestCase):
    def test_without_the_guard_dir_nothing_changes(self):
        tmp = tempfile.mkdtemp(prefix="ferry-local-models-noguard-")
        home = os.path.join(tmp, "home")
        os.makedirs(home)
        s = Sup(tmp, "a", env={"HOME": home, "XDG_STATE_HOME": os.path.join(tmp, "state")})
        try:
            st = s.status()
            for k in ("name", "ram_gb", "ram_budget_gb"):
                self.assertNotIn(k, st)
            self.assertEqual(s.chat()[0], 200)
            # v1.60.0 had no such route: it is an ordinary request, so the
            # supervisor proxies it to the backend (the fake answers with its pid).
            code, body = s.req("POST", "/ferry/local/unload")
            self.assertEqual(code, 200, body)
            self.assertEqual(json.loads(body)["pid"], s.pids()[0])
            self.assertEqual(s.status()["state"], "ready")
            self.assertEqual(len(s.pids()), 1)
            written = sorted(os.path.relpath(os.path.join(d, f), tmp)
                             for d, _, fs in os.walk(tmp) for f in fs)
            self.assertEqual(written, ["a/backend.log", "a/mlx_vlm.server", "a/starts", "a/sup.log"])
        finally:
            s.stop()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)

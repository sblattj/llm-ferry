#!/usr/bin/env python3
"""On-demand supervisor for ferry's local GPU lanes (issue #8).

The local model (Inkling 2 Mini, ~16 GB of MLX weights) is not a service that
should stay up: it should come up for a request, do the work, then go down.
This process sits where the route config already points (127.0.0.1:8092, the
backend of both `local-orch` and `local-sub`) and costs no GPU memory while
idle:

  * the first inference request starts `mlx_vlm.server` on an internal
    loopback port, waits (bounded) until its /health reports the weights
    resident (model_ready, no preload in progress), then proxies the request,
    streaming included. mlx_vlm.server answers /v1/models as soon as it binds,
    before the weights load, so that route is only the fallback for a server
    with no /health;
  * concurrent first requests share ONE start;
  * a start that crashes or exceeds --start-timeout fails the request with a
    clear 503 (local lanes have no cloud fallback, on purpose);
  * when no request is in flight for --idle-secs, the server is stopped and
    its memory freed; the next request starts it again;
  * probes (GET /v1/models, /health*, /ferry/local) never start the model and
    never reset the idle clock, so status checks and dashboards cannot keep
    16 GB warm.

No orphans. macOS has no parent-death signal, so the backend runs under a tiny
guard (this same file, `--guard`) that holds the read end of a pipe from the
supervisor. When the supervisor dies for ANY reason, SIGKILL included, the
kernel closes the pipe, the guard reads EOF and kills the backend. On start
the supervisor also reaps a stale `mlx_vlm.server` left on its backend port by
an earlier run, and refuses (without killing) a foreign process holding it.

Several local models (LOCAL_EXTRA_MODELS) each run their own supervisor. With
--ram-guard-dir they share a memory guard that keeps AT MOST ONE local model
resident, whatever the budget: before a start, a supervisor takes
DIR/guard.lock, reads the other supervisors' entries (DIR/<name>.json: name,
supervisor_pid, port, gb, since) and asks every idle peer, oldest first, to
unload (POST /ferry/local/unload, a route that exists only with the guard on).
If a peer is still loaded afterwards (busy, or its unload failed), the request
fails with a 503 that names it ("memory guard: one local model at a time; ...").
A model whose own --ram-gb passes --ram-budget-gb fails the same way. Without
--ram-guard-dir nothing here reads or writes a file.

Standard library only: `ferry up --local-orch` runs without litellm, and the
tests run under plain python3.
"""
import argparse
import fcntl
import glob
import http.client
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver

# HTTPServer.server_bind calls socket.getfqdn(host) before it listens: a reverse
# lookup that macOS sends through mDNS even for 127.0.0.1, and that can stall
# for over a minute (70 s on a CI runner) while the port stays closed. Nothing
# here reads server_name, so bind without the lookup.
class NoLookupThreadingHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


MARKER = "ferry-local-ondemand-marker"
HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length", "host",
}
DEFAULT_IDLE_SECS = 300
DEFAULT_START_TIMEOUT = 600
GUARD_LOCK_TIMEOUT = 30     # bounded wait for DIR/guard.lock
GUARD_PROBE_TIMEOUT = 3     # GET a peer's /ferry/local
GUARD_UNLOAD_TIMEOUT = 90   # POST a peer's unload: covers its _stop_proc


def log(msg):
    sys.stdout.write("%s [local-ondemand] %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), msg))
    sys.stdout.flush()


# ── guard: the backend's parent, alive only while the supervisor is ─────────

def run_guard(cmd):
    """Run cmd as a child; kill it when stdin hits EOF (the supervisor died or
    asked for a stop) or when we get SIGTERM/SIGINT. Exit with its status."""
    child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL)
    stopping = threading.Event()

    def stop_child(*_):
        if stopping.is_set():
            return
        stopping.set()
        if child.poll() is None:
            try:
                child.terminate()
            except ProcessLookupError:
                return
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()

    def watch_stdin():
        # Raw fd reads, never sys.stdin: a daemon thread blocked inside a
        # buffered reader when the interpreter finalizes makes CPython abort
        # (Py_FatalError in _enter_buffered_busy), which macOS reports as a
        # "Python quit unexpectedly" crash dialog.
        try:
            while os.read(0, 4096):
                pass
        except OSError:
            pass
        stop_child()

    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=stop_child, daemon=True).start())
    signal.signal(signal.SIGINT, lambda *_: threading.Thread(target=stop_child, daemon=True).start())
    threading.Thread(target=watch_stdin, daemon=True).start()
    rc = child.wait()
    return rc if rc >= 0 else 128 - rc


# ── port helpers ──────────────────────────────────────────────────────────────

def port_holders(port):
    """PIDs listening on 127.0.0.1/any :port (via lsof; empty if none)."""
    try:
        out = subprocess.run(["lsof", "-nP", "-tiTCP:%d" % port, "-sTCP:LISTEN"],
                             capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [int(p) for p in out.split() if p.strip().isdigit()]


def proc_args(pid):
    try:
        return subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                              capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


def port_open(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


class StartError(Exception):
    pass


# ── the memory guard shared by several supervisors ───────────────────────────

def pid_alive(pid):
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError, OverflowError):
        return False
    return True


def peer_request(port, method, path, timeout):
    """(status, parsed JSON or None) from a peer supervisor; (None, None) on error."""
    try:
        c = http.client.HTTPConnection("127.0.0.1", int(port), timeout=timeout)
        try:
            c.request(method, path, body=b"" if method == "POST" else None,
                      headers={"Content-Length": "0"} if method == "POST" else {})
            r = c.getresponse()
            body = r.read()
        finally:
            c.close()
    except (OSError, http.client.HTTPException, ValueError):
        return None, None
    try:
        return r.status, json.loads(body or b"null")
    except ValueError:
        return r.status, None


class RamGuard:
    """One supervisor's view of the memory guard: one model at a time, within the budget (see the module doc).

    Each supervisor owns DIR/<name>.json while its backend is starting or
    loaded. The lock is held while deciding and while asking peers to unload,
    never while this model loads, and a peer answers an unload with its own
    Backend.cond only, so no supervisor waits on another's guard.lock.
    """

    def __init__(self, gdir, name, gb, budget, port, lock_timeout=GUARD_LOCK_TIMEOUT):
        self.dir = gdir
        self.name = name
        self.gb = float(gb)
        self.budget = float(budget)
        self.port = port
        self.lock_timeout = lock_timeout
        self.entry = os.path.join(gdir, "%s.json" % name)

    def _lock(self):
        os.makedirs(self.dir, exist_ok=True)
        fd = os.open(os.path.join(self.dir, "guard.lock"), os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + self.lock_timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise StartError("memory guard: %s/guard.lock still held after %ss"
                                     % (self.dir, self.lock_timeout))
                time.sleep(0.05)

    def others(self):
        """Live entries of the other supervisors, oldest first; stale ones are deleted."""
        out = []
        for path in glob.glob(os.path.join(self.dir, "*.json")):
            if os.path.abspath(path) == os.path.abspath(self.entry):
                continue
            try:
                with open(path) as f:
                    e = json.load(f)
                pid = int(e["supervisor_pid"])
                e["gb"] = float(e["gb"])
                int(e["port"])
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if pid == os.getpid():
                continue
            if not pid_alive(pid):
                log("memory guard: dropping a stale entry %s (supervisor pid %d is gone)"
                    % (os.path.basename(path), pid))
                try:
                    os.remove(path)
                except OSError:
                    pass
                continue
            out.append(e)
        out.sort(key=lambda e: float(e.get("since") or 0))
        return out

    def _write_entry(self):
        tmp = "%s.%d.tmp" % (self.entry, os.getpid())
        with open(tmp, "w") as f:
            json.dump({"name": self.name, "supervisor_pid": os.getpid(), "port": self.port,
                       "gb": self.gb, "since": time.time()}, f)
        os.replace(tmp, self.entry)

    def reserve(self):
        """Make room for this model, then claim it; raise StartError if it cannot.

        At most one local model is resident at a time, whatever the budget:
        every other loaded model must unload first, and a busy one (or one
        that will not unload) fails this start. The budget is a second check.
        """
        fd = self._lock()
        try:
            others = self.others()
            for e in list(others):
                code, st = peer_request(e["port"], "GET", "/ferry/local", GUARD_PROBE_TIMEOUT)
                if code != 200 or not isinstance(st, dict) or st.get("inflight") != 0:
                    continue
                code, res = peer_request(e["port"], "POST", "/ferry/local/unload",
                                         GUARD_UNLOAD_TIMEOUT)
                if code == 200 and isinstance(res, dict) and res.get("unloaded"):
                    log("memory guard: unloaded idle %s (%s GB); one local model at a time"
                        % (e.get("name"), fmt_gb(e["gb"])))
            if others:
                others = self.others()
            if others:
                names = [str(e.get("name")) for e in others]
                raise StartError("memory guard: one local model at a time; %s %s busy"
                                 % (", ".join(names), "is" if len(names) == 1 else "are"))
            if self.gb > self.budget:
                raise StartError("memory guard: %s needs %s GB, more than the budget %s GB"
                                 % (self.name, fmt_gb(self.gb), fmt_gb(self.budget)))
            self._write_entry()
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def release(self):
        try:
            os.remove(self.entry)
        except FileNotFoundError:
            pass
        except OSError as e:
            log("memory guard: could not remove %s: %s" % (self.entry, e))


def fmt_gb(x):
    x = float(x)
    return str(int(x)) if x == int(x) else str(x)


# ── the backend lifecycle ─────────────────────────────────────────────────────

class Backend:
    """One backend process, started on demand and stopped when idle.

    States: stopped -> starting -> ready -> stopping -> stopped. All state
    changes happen under self.cond; the slow parts (spawn + readiness wait,
    terminate + wait) run outside it, flagged by the transient states so other
    threads wait on the condition instead of racing.
    """

    def __init__(self, cmd, port, idle_secs, start_timeout, backend_log=None,
                 stale_match=("mlx_vlm.server",), guard=None):
        self.cmd = list(cmd)
        self.guard = guard
        self.port = port
        self.idle_secs = idle_secs
        self.start_timeout = start_timeout
        self.backend_log = backend_log
        self.stale_match = stale_match
        self.cond = threading.Condition()
        self.state = "stopped"
        self.proc = None
        self.guard_pipe = None
        self.inflight = 0
        self.last_activity = time.monotonic()
        self.last_error = ""
        self.started_at = None
        self.starts = 0
        self.stops = 0

    # -- public API used by the proxy ------------------------------------------

    def acquire(self):
        """Block until the backend is ready, then count one in-flight request.
        Raises StartError if the start fails or times out."""
        deadline = time.monotonic() + self.start_timeout + 30
        with self.cond:
            while True:
                if self.state == "ready":
                    if self.proc is not None and self.proc.poll() is None:
                        self.inflight += 1
                        self.last_activity = time.monotonic()
                        return
                    self._mark_dead_locked("backend exited unexpectedly (rc=%s)" % (
                        self.proc.returncode if self.proc else "?"))
                if self.state == "stopped":
                    self.state = "starting"
                    break  # this thread does the start, outside the lock
                # starting or stopping: wait for the other thread to finish
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise StartError("timed out waiting for the local backend")
                self.cond.wait(timeout=min(remaining, 1.0))
                if self.state == "stopped" and self.last_error and self._failed_recently:
                    raise StartError(self.last_error)
        # We own the start. The memory guard (if any) runs first, outside
        # self.cond, so probes and an unload request are never blocked by it.
        try:
            if self.guard is not None:
                try:
                    self.guard.reserve()
                except OSError as e:
                    raise StartError("memory guard: %s" % e)
            try:
                self._start()
            except StartError:
                self._guard_release()
                raise
        except StartError as e:
            with self.cond:
                self.state = "stopped"
                self.last_error = str(e)
                self._failed_recently = True
                self.cond.notify_all()
            # Let waiters see the failure, then clear the flag so the NEXT
            # request (not this burst) gets a fresh try.
            threading.Timer(1.5, self._clear_failed).start()
            raise
        with self.cond:
            self.state = "ready"
            self.last_error = ""
            self.inflight += 1
            self.last_activity = time.monotonic()
            self.cond.notify_all()

    _failed_recently = False

    def _clear_failed(self):
        with self.cond:
            self._failed_recently = False

    def release(self):
        with self.cond:
            self.inflight = max(0, self.inflight - 1)
            self.last_activity = time.monotonic()
            self.cond.notify_all()

    def status(self):
        with self.cond:
            idle_for = time.monotonic() - self.last_activity
            st = {
                "state": self.state,
                "backend_pid": self.backend_pid(),
                "guard_pid": self.proc.pid if self.proc else None,
                "backend_port": self.port,
                "inflight": self.inflight,
                "idle_secs": self.idle_secs,
                "idle_for": round(idle_for, 1) if self.state == "ready" else None,
                "starts": self.starts,
                "stops": self.stops,
                "last_error": self.last_error,
            }
        if self.guard is not None:
            st["name"] = self.guard.name
            st["ram_gb"] = self.guard.gb
            st["ram_budget_gb"] = self.guard.budget
        return st

    def _guard_release(self):
        if self.guard is not None:
            self.guard.release()

    def unload(self):
        """A peer's memory guard asks for room: stop a loaded, idle backend.
        Returns (True, 0) when stopped, else (False, inflight)."""
        with self.cond:
            if self.state != "ready" or self.inflight > 0:
                return False, self.inflight
            if self.proc is None or self.proc.poll() is not None:
                self._mark_dead_locked("backend exited unexpectedly (rc=%s)" % (
                    self.proc.returncode if self.proc else "?"))
                return True, 0
            self.state = "stopping"
        log("a peer's memory guard asked for room: stopping the idle backend")
        self._stop_proc()
        self._guard_release()
        with self.cond:
            self.state = "stopped"
            self.stops += 1
            self.cond.notify_all()
        return True, 0

    def backend_pid(self):
        if not self.proc or self.proc.poll() is not None:
            return None
        try:
            out = subprocess.run(["pgrep", "-P", str(self.proc.pid)],
                                 capture_output=True, text=True, timeout=5).stdout.split()
            return int(out[0]) if out else None
        except (OSError, subprocess.TimeoutExpired, ValueError):
            return None

    def reap_idle(self):
        """Called periodically: stop an idle backend, notice a dead one."""
        with self.cond:
            if self.state != "ready":
                return
            if self.proc is None or self.proc.poll() is not None:
                self._mark_dead_locked("backend exited unexpectedly (rc=%s)" % (
                    self.proc.returncode if self.proc else "?"))
                return
            if self.inflight > 0:
                return
            if time.monotonic() - self.last_activity < self.idle_secs:
                return
            self.state = "stopping"
        log("idle %ss with nothing in flight: stopping the backend" % self.idle_secs)
        self._stop_proc()
        self._guard_release()
        with self.cond:
            self.state = "stopped"
            self.stops += 1
            self.cond.notify_all()

    def shutdown(self):
        with self.cond:
            self.state = "stopping"
        self._stop_proc()
        self._guard_release()
        with self.cond:
            self.state = "stopped"
            self.cond.notify_all()

    # -- internals -------------------------------------------------------------

    def _mark_dead_locked(self, why):
        log(why)
        self.last_error = why
        self._close_pipe()
        self.proc = None
        self._guard_release()
        self.state = "stopped"
        self.cond.notify_all()

    def _close_pipe(self):
        if self.guard_pipe is not None:
            try:
                self.guard_pipe.close()
            except OSError:
                pass
            self.guard_pipe = None

    def _reap_stale(self):
        holders = port_holders(self.port)
        if not holders and not port_open(self.port):
            return
        if not holders:
            raise StartError("backend port :%d is taken by a process lsof cannot see" % self.port)
        for pid in holders:
            args = proc_args(pid)
            if any(m in args for m in self.stale_match) and ("--port %d" % self.port) in args:
                log("reaping a stale backend on :%d (pid %d: %s)" % (self.port, pid, args[:160]))
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    continue
            else:
                raise StartError("backend port :%d is held by another program (pid %d: %s); "
                                 "not killing it" % (self.port, pid, args[:160]))
        for _ in range(100):
            if not port_open(self.port):
                return
            time.sleep(0.1)
        for pid in port_holders(self.port):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        time.sleep(0.5)
        if port_open(self.port):
            raise StartError("could not free backend port :%d" % self.port)

    def _start(self):
        self._reap_stale()
        out = subprocess.DEVNULL
        if self.backend_log:
            out = open(self.backend_log, "ab")
        r, w = os.pipe()
        log("starting the backend: %s" % " ".join(self.cmd))
        t0 = time.monotonic()
        try:
            proc = subprocess.Popen(
                [sys.executable, os.path.abspath(__file__), "--guard", MARKER, "--"] + self.cmd,
                stdin=r, stdout=out, stderr=subprocess.STDOUT, start_new_session=True,
                close_fds=True)
        except OSError as e:
            os.close(r)
            os.close(w)
            raise StartError("could not launch the backend: %s" % e)
        finally:
            if out is not subprocess.DEVNULL:
                out.close()
        os.close(r)
        self.proc = proc
        self.guard_pipe = os.fdopen(w, "wb", buffering=0)
        self.starts += 1
        while True:
            if proc.poll() is not None:
                self._close_pipe()
                self.proc = None
                raise StartError("the local backend exited during start (rc=%s)%s" % (
                    proc.returncode, "; see %s" % self.backend_log if self.backend_log else ""))
            if time.monotonic() - t0 > self.start_timeout:
                self._stop_proc()
                raise StartError("the local backend was not ready after %ss; stopped it" % self.start_timeout)
            if self._backend_ready():
                break
            time.sleep(0.25)
        self.started_at = time.monotonic()
        log("backend ready in %.1fs (guard pid %d)" % (time.monotonic() - t0, proc.pid))

    def _get(self, path):
        try:
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
            try:
                c.request("GET", path)
                resp = c.getresponse()
                return resp.status, resp.read()
            finally:
                c.close()
        except (OSError, http.client.HTTPException):
            return None, b""

    def _backend_ready(self):
        """True once the weights are resident, not merely once the port binds.

        mlx_vlm.server's /health carries model_ready and preload_in_progress;
        until those say loaded, chats get 503 model_loading. A server without
        /health (404) falls back to /v1/models answering 2xx.
        """
        code, body = self._get("/health")
        if code is None:
            return False
        if 200 <= code < 300:
            try:
                h = json.loads(body or b"{}")
            except ValueError:
                h = {}
            if not isinstance(h, dict):
                return True
            if h.get("preload_in_progress"):
                return False
            return h.get("model_ready", True) is not False
        if code == 404:
            code, _ = self._get("/v1/models")
            return code is not None and 200 <= code < 300
        return False

    def _stop_proc(self):
        proc = self.proc
        if proc is None:
            return
        # Closing the pipe is the guard's stop signal; SIGTERM to the group is
        # the belt-and-braces path, SIGKILL the last resort.
        self._close_pipe()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)
            except (ProcessLookupError, subprocess.TimeoutExpired):
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait(timeout=10)
        self.proc = None
        log("backend stopped")


# ── the proxy ─────────────────────────────────────────────────────────────────

def is_probe(method, path):
    p = path.split("?", 1)[0].rstrip("/")
    if method not in ("GET", "HEAD"):
        return False
    return p in ("", "/v1/models", "/models", "/ferry/local") or p.startswith("/health")


def make_handler(backend, model_id):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "ferry-local-ondemand"

        def log_message(self, fmt, *args):  # quiet: one line per request below
            pass

        def _json(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _read_body(self):
            if "chunked" in self.headers.get("Transfer-Encoding", "").lower():
                chunks = []
                while True:
                    size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                    if size == 0:
                        self.rfile.readline()
                        break
                    chunks.append(self.rfile.read(size))
                    self.rfile.readline()
                return b"".join(chunks)
            n = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(n) if n else b""

        def _probe(self):
            p = self.path.split("?", 1)[0].rstrip("/")
            if p == "/ferry/local":
                return self._json(200, backend.status())
            if p in ("/v1/models", "/models"):
                return self._json(200, {"object": "list", "data": [
                    {"id": model_id, "object": "model", "created": 0, "owned_by": "ferry-local"}]})
            return self._json(200, {"status": "ok", "backend": backend.status()["state"]})

        def _handle(self):
            if is_probe(self.command, self.path):
                return self._probe()
            if (backend.guard is not None and self.command == "POST"
                    and self.path.split("?", 1)[0].rstrip("/") == "/ferry/local/unload"):
                self._read_body()
                done, inflight = backend.unload()
                if done:
                    return self._json(200, {"unloaded": True})
                return self._json(409, {"unloaded": False, "inflight": inflight})
            body = self._read_body()
            try:
                backend.acquire()
            except StartError as e:
                log("%s %s -> 503: %s" % (self.command, self.path, e))
                return self._json(503, {"error": {
                    "message": "local lane unavailable: %s" % e,
                    "type": "local_backend_unavailable", "code": 503}})
            try:
                self._proxy(body)
            finally:
                backend.release()

        def _proxy(self, body):
            headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP_BY_HOP}
            headers["Content-Length"] = str(len(body))
            conn = http.client.HTTPConnection("127.0.0.1", backend.port, timeout=1800)
            try:
                try:
                    conn.request(self.command, self.path, body=body, headers=headers)
                    resp = conn.getresponse()
                except (OSError, http.client.HTTPException) as e:
                    return self._json(502, {"error": {
                        "message": "local backend error: %s" % e,
                        "type": "local_backend_error", "code": 502}})
                length = resp.getheader("Content-Length")
                self.send_response(resp.status, resp.reason)
                for k, v in resp.getheaders():
                    if k.lower() not in HOP_BY_HOP:
                        self.send_header(k, v)
                chunked = length is None
                if chunked:
                    self.send_header("Transfer-Encoding", "chunked")
                else:
                    self.send_header("Content-Length", length)
                self.end_headers()
                try:
                    while True:
                        data = resp.read1(65536)
                        if not data:
                            break
                        if chunked:
                            self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                        else:
                            self.wfile.write(data)
                        self.wfile.flush()
                    if chunked:
                        self.wfile.write(b"0\r\n\r\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                    log("client dropped %s %s mid-response" % (self.command, self.path))
            finally:
                conn.close()

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = do_HEAD = _handle

    return Handler


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--guard"]:
        rest = argv[1:]
        if rest[:1] == [MARKER]:
            rest = rest[1:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        rc = run_guard(rest)
        # os._exit, not a normal return: the stdin watcher may still be
        # blocked in read(), and interpreter teardown under a live daemon
        # thread is what aborts. Nothing is left to flush in the guard.
        os._exit(rc)

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--port", type=int, required=True, help="where clients reach the lane")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--backend-port", type=int, required=True)
    ap.add_argument("--idle-secs", type=float,
                    default=float(os.environ.get("FERRY_LOCAL_IDLE_SECS", DEFAULT_IDLE_SECS)))
    ap.add_argument("--start-timeout", type=float,
                    default=float(os.environ.get("FERRY_LOCAL_START_TIMEOUT", DEFAULT_START_TIMEOUT)))
    ap.add_argument("--backend-log", default=None)
    ap.add_argument("--model-id", default="local")
    ap.add_argument("--marker", default=MARKER, help="argv sentinel for ferry down")
    ap.add_argument("--name", default=None, help="this model's name in the memory guard")
    ap.add_argument("--ram-guard-dir", default=None,
                    help="share the one-model-at-a-time guard with the other supervisors using this dir")
    ap.add_argument("--ram-gb", type=float, default=None, help="this model's peak GB estimate")
    ap.add_argument("--ram-budget-gb", type=float, default=None, help="the most GB one model may need")
    ap.add_argument("cmd", nargs=argparse.REMAINDER, help="-- backend command line")
    a = ap.parse_args(argv)
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd:
        ap.error("missing the backend command after --")

    guard = None
    if a.ram_guard_dir:
        if not a.name or a.ram_gb is None or a.ram_budget_gb is None:
            ap.error("--ram-guard-dir needs --name, --ram-gb and --ram-budget-gb")
        if not all(ch.isalnum() or ch in "-_" for ch in a.name):
            ap.error("--name may hold only letters, digits, '-' and '_'")
        guard = RamGuard(a.ram_guard_dir, a.name, a.ram_gb, a.ram_budget_gb, a.port)
    backend = Backend(cmd, a.backend_port, a.idle_secs, a.start_timeout, a.backend_log,
                      guard=guard)
    ThreadingHTTPServer.allow_reuse_address = True
    ThreadingHTTPServer.daemon_threads = True
    # socketserver's default listen backlog is 5: a burst of concurrent agent
    # requests (the front runs several workers) would get connection resets.
    ThreadingHTTPServer.request_queue_size = 256
    try:
        server = NoLookupThreadingHTTPServer((a.host, a.port), make_handler(backend, a.model_id))
    except OSError as e:
        log("cannot listen on %s:%d: %s" % (a.host, a.port, e))
        return 1

    def on_signal(signum, _frame):
        log("signal %d: stopping the backend and exiting" % signum)
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)

    def reaper():
        while True:
            time.sleep(min(1.0, max(0.1, a.idle_secs / 4)))
            try:
                backend.reap_idle()
            except Exception as e:  # never let the reaper die silently
                log("reaper error: %r" % e)

    threading.Thread(target=reaper, daemon=True).start()
    log("listening on %s:%d; backend :%d starts on demand, stops after %ss idle (start timeout %ss)"
        % (a.host, a.port, a.backend_port, a.idle_secs, a.start_timeout))
    if guard is not None:
        log("memory guard on: %s needs %s GB of a %s GB budget shared through %s"
            % (guard.name, fmt_gb(guard.gb), fmt_gb(guard.budget), guard.dir))
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        backend.shutdown()
        server.server_close()
        log("exited")
    # Handler and reaper daemon threads may still be writing to stdout; skip
    # interpreter teardown (see watch_stdin) after an explicit flush.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    sys.exit(main())

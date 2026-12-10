#!/usr/bin/env python3
"""Stdlib unittest for `ferry forwarder` (issue #14) and the places that use it.

Run:  python3 lib/ferry-forwarder.test.py

macOS Local Network privacy can stop non-Apple binaries (bun, node, opencode,
Claude Code) from reaching a LAN gateway while Apple's curl and perl still get
through. `ferry forwarder install` runs Apple's /usr/bin/perl as a per-user
LaunchAgent that relays 127.0.0.1:<port> to the gateway; loopback is not
covered by Local Network privacy.

Everything runs the REAL built ./ferry against a throwaway $HOME:
  * launchctl is a stub (FERRY_LAUNCHCTL) that logs its argv and, on
    `bootstrap`, really starts the plist's ProgramArguments, so the relay that
    `install` wrote is exercised end to end against a stub gateway. `bootout`
    stops it. The real launchctl and the real LaunchAgents are never touched.
  * The LaunchAgents dir is a temp dir (FERRY_LAUNCHAGENTS_DIR).
  * The Local Network probe (a non-Apple runtime trying the gateway) is a stub
    command (FERRY_LOCALNET_PROBE) that succeeds or fails on demand.
"""
import json
import os
import plistlib
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FERRY = os.path.join(REPO, "ferry")
LABEL = "com.llm-ferry.forwarder"
DARWIN = sys.platform == "darwin"

BIG = b"x" * (3 * 1024 * 1024 + 17)  # bigger than one 64 KiB read, odd length


class Gateway(BaseHTTPRequestHandler):
    """A stand-in for the ferry front door: /v1/models and a large body."""

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/v1/models"):
            body = json.dumps({"data": [{"id": "heavy"}, {"id": "flash"}]}).encode()
        elif self.path == "/big":
            body = BIG
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


def start_server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


STUB_LAUNCHCTL = r'''#!%(py)s
import os, plistlib, signal, subprocess, sys
LOG, STATE = %(log)r, %(state)r
args = sys.argv[1:]
with open(LOG, "a") as f:
    f.write(" ".join(args) + "\n")
def alive():
    try:
        pid = int(open(STATE).read())
        os.kill(pid, 0)
        return pid
    except Exception:
        return 0
if args and args[0] == "bootstrap":
    d = plistlib.load(open(args[2], "rb"))
    log = d.get("StandardErrorPath") or os.devnull
    out = open(log, "a")
    p = subprocess.Popen(d["ProgramArguments"], stdout=out, stderr=out,
                         stdin=subprocess.DEVNULL, start_new_session=True)
    open(STATE, "w").write(str(p.pid))
    sys.exit(0)
if args and args[0] == "bootout":
    pid = alive()
    if not pid:
        sys.exit(3)
    try:
        os.killpg(pid, signal.SIGTERM)
    except Exception:
        pass
    os.remove(STATE)
    sys.exit(0)
if args and args[0] == "print":
    sys.exit(0 if alive() else 113)
sys.exit(0)
'''


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ferry-fwd-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        self.fdir = os.path.join(self.home, ".config", "ferry")
        os.makedirs(self.fdir)
        self.agents = os.path.join(self.tmp, "LaunchAgents")
        self.plist = os.path.join(self.agents, LABEL + ".plist")
        self.log = os.path.join(self.tmp, "launchctl.log")
        self.state = os.path.join(self.tmp, "launchctl.pid")
        self.stub = os.path.join(self.tmp, "launchctl-stub")
        with open(self.stub, "w") as f:
            f.write(STUB_LAUNCHCTL % {"py": sys.executable, "log": self.log, "state": self.state})
        os.chmod(self.stub, 0o755)
        self.addCleanup(self.kill_relay)
        # Probe stubs: a non-Apple runtime that does / does not reach the gateway.
        self.probe_ok = os.path.join(self.tmp, "probe-ok")
        self.probe_blocked = os.path.join(self.tmp, "probe-blocked")
        with open(self.probe_ok, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        with open(self.probe_blocked, "w") as f:
            f.write("#!/bin/sh\necho 'connect EHOSTUNREACH' >&2\nexit 1\n")
        os.chmod(self.probe_ok, 0o755)
        os.chmod(self.probe_blocked, 0o755)
        self.gw = start_server()
        self.addCleanup(self.gw.server_close)
        self.addCleanup(self.gw.shutdown)
        self.gw_port = self.gw.server_address[1]

    def kill_relay(self):
        try:
            pid = int(open(self.state).read())
            os.killpg(pid, signal.SIGTERM)
        except Exception:
            pass

    def write_client(self, host="127.0.0.1", port=None, **extra):
        d = {"host": host, "port": str(port or self.gw_port), "share_port": "8095",
             "name": "testbox", **extra}
        with open(os.path.join(self.fdir, "client.json"), "w") as f:
            json.dump(d, f)

    def env(self, **extra):
        e = dict(os.environ, HOME=self.home, TMPDIR=self.tmp,
                 FERRY_LAUNCHAGENTS_DIR=self.agents, FERRY_LAUNCHCTL=self.stub,
                 FERRY_LOCALNET_PROBE=self.probe_ok)
        for k in ("OPENCODE_CONFIG", "OPENCODE_TUI_CONFIG", "ANTHROPIC_BASE_URL",
                  "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"):
            e.pop(k, None)
        e.update(extra)
        return e

    def ferry(self, *args, rc=0, **envx):
        p = subprocess.run([FERRY, *args], env=self.env(**envx), capture_output=True,
                           text=True, timeout=120, cwd=self.home)
        if rc is not None:
            self.assertEqual(p.returncode, rc,
                             f"ferry {' '.join(args)}: rc={p.returncode}\n"
                             f"stdout={p.stdout}\nstderr={p.stderr}")
        return p.stdout + p.stderr

    def calls(self):
        if not os.path.exists(self.log):
            return []
        return [l.strip() for l in open(self.log) if l.strip()]

    def fake_forwarder(self, target_port=None, up=True):
        """A plist as `install` writes it, plus (when up) something answering
        /v1/models on its listen port: the state opencode/claude/status read."""
        lport = free_port()
        if up:
            srv = ThreadingHTTPServer(("127.0.0.1", lport), Gateway)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
        os.makedirs(self.agents, exist_ok=True)
        d = {"Label": LABEL,
             "ProgramArguments": ["/usr/bin/perl", os.path.join(self.fdir, "forwarder", "ferry-forwarder.pl"),
                                  f"127.0.0.1:{lport}", f"127.0.0.1:{target_port or self.gw_port}"]}
        with open(self.plist, "wb") as f:
            plistlib.dump(d, f)
        return lport


@unittest.skipUnless(DARWIN, "launchd / Local Network privacy are macOS-only")
class ForwarderInstall(Base):
    def install(self, *extra, rc=0):
        self.lport = free_port()
        return self.ferry("forwarder", "install", "--listen", f"127.0.0.1:{self.lport}", *extra, rc=rc)

    def test_install_writes_plist_script_and_relays_end_to_end(self):
        self.write_client()
        out = self.install()
        self.assertTrue(os.path.exists(self.plist), out)
        lint = subprocess.run(["plutil", "-lint", self.plist], capture_output=True, text=True)
        self.assertEqual(lint.returncode, 0, lint.stdout)
        d = plistlib.load(open(self.plist, "rb"))
        self.assertEqual(d["Label"], LABEL)
        pa = d["ProgramArguments"]
        self.assertEqual(pa[0], "/usr/bin/perl")  # Apple's perl: allowed through
        self.assertEqual(pa[2:], [f"127.0.0.1:{self.lport}", f"127.0.0.1:{self.gw_port}"])
        script = pa[1]
        self.assertTrue(script.startswith(os.path.join(self.home, ".config", "ferry")), script)
        self.assertTrue(os.path.exists(script))
        chk = subprocess.run(["/usr/bin/perl", "-c", script], capture_output=True, text=True)
        self.assertEqual(chk.returncode, 0, chk.stderr)
        self.assertTrue(d["RunAtLoad"])
        self.assertTrue(d["KeepAlive"])
        self.assertTrue(any(c.startswith("bootstrap gui/") and c.endswith(self.plist) for c in self.calls()))
        self.assertIn("answered", out)
        # The relay really carries a large body unchanged.
        body = subprocess.run(["curl", "-fsS", "-m", "20", f"http://127.0.0.1:{self.lport}/big"],
                              capture_output=True, timeout=30).stdout
        self.assertEqual(len(body), len(BIG))
        self.assertEqual(body, BIG)

    def test_status_then_uninstall(self):
        self.write_client()
        self.install()
        st = self.ferry("forwarder", "status")
        self.assertIn("installed: yes", st)
        self.assertIn("loaded:    yes", st)
        self.assertIn(f"127.0.0.1:{self.lport} -> 127.0.0.1:{self.gw_port}", st)
        self.assertIn("answering: yes", st)
        out = self.ferry("forwarder", "uninstall")
        self.assertFalse(os.path.exists(self.plist))
        self.assertFalse(os.path.exists(os.path.join(self.fdir, "forwarder", "ferry-forwarder.pl")))
        self.assertTrue(any(c.startswith("bootout gui/") and c.endswith(LABEL) for c in self.calls()))
        # Configs wired through the relay would now point at a dead port: say so.
        self.assertIn("ferry update", out)
        st = self.ferry("forwarder", "status")
        self.assertIn("installed: no", st)

    def test_uninstall_when_nothing_installed_is_fine(self):
        self.write_client()
        out = self.ferry("forwarder", "uninstall")
        self.assertIn("not installed", out)

    def test_reinstall_replaces_running_copy(self):
        self.write_client()
        self.install()
        lport = self.lport
        out = self.ferry("forwarder", "install", "--listen", f"127.0.0.1:{lport}")
        self.assertIn("answered", out)

    def test_dry_run_writes_nothing(self):
        self.write_client()
        out = self.install("--dry-run")
        self.assertFalse(os.path.exists(self.plist))
        self.assertEqual(self.calls(), [])
        self.assertIn("<string>/usr/bin/perl</string>", out)

    def test_refuses_on_a_host(self):
        out = self.install(rc=1)
        self.assertIn("client", out)
        self.assertFalse(os.path.exists(self.plist))

    def test_refuses_non_loopback_listen(self):
        self.write_client()
        out = self.ferry("forwarder", "install", "--listen", "0.0.0.0:18090", rc=2)
        self.assertIn("loopback", out)
        self.assertFalse(os.path.exists(self.plist))

    def test_refuses_a_port_someone_else_holds(self):
        self.write_client()
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        self.addCleanup(s.close)
        port = s.getsockname()[1]
        out = self.ferry("forwarder", "install", "--listen", f"127.0.0.1:{port}", rc=1)
        self.assertIn("already listens", out)
        self.assertFalse(os.path.exists(self.plist))

    def test_refuses_a_foreign_port_without_stopping_the_running_copy(self):
        self.write_client()
        self.install()
        before = len(self.calls())
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        self.addCleanup(s.close)
        out = self.ferry("forwarder", "install", "--listen", f"127.0.0.1:{s.getsockname()[1]}", rc=1)
        self.assertIn("already listens", out)
        self.assertEqual(self.calls()[before:], [], "the running copy was booted out")
        d = plistlib.load(open(self.plist, "rb"))
        self.assertEqual(d["ProgramArguments"][2], f"127.0.0.1:{self.lport}")
        socket.create_connection(("127.0.0.1", self.lport), 2).close()  # still answering

    def test_refuses_a_target_that_is_its_own_listen_address(self):
        self.write_client()
        port = free_port()
        out = self.ferry("forwarder", "install", "--listen", f"127.0.0.1:{port}",
                         "--target", f"127.0.0.1:{port}", rc=2)
        self.assertIn("dial itself", out)
        self.assertFalse(os.path.exists(self.plist))

    def test_refuses_a_wildcard_target_on_the_listen_port(self):
        self.write_client()
        port = free_port()
        out = self.ferry("forwarder", "install", "--listen", f"127.0.0.1:{port}",
                         "--target", f"0.0.0.0:{port}", rc=2)
        self.assertIn("dial itself", out)

    def test_localhost_listen_is_written_as_127_0_0_1(self):
        self.write_client()
        port = free_port()
        self.ferry("forwarder", "install", "--listen", f"localhost:{port}", "--dry-run")
        out = self.ferry("forwarder", "install", "--listen", f"localhost:{port}")
        self.lport = port
        d = plistlib.load(open(self.plist, "rb"))
        self.assertEqual(d["ProgramArguments"][2], f"127.0.0.1:{port}")
        self.assertIn(f"http://127.0.0.1:{port}", out)

    def test_the_relay_refuses_to_dial_itself(self):
        """Whatever name gets the relay to its own port (the shell guard only
        sees the literal target), the Perl child refuses instead of forking a
        connection per connection until the process table is full."""
        script = os.path.join(self.tmp, "relay.pl")
        src = subprocess.run(["zsh", "-c", "source lib/ferry-forwarder.zsh; _ferry_forwarder_perl"],
                             cwd=REPO, capture_output=True, text=True, check=True).stdout
        with open(script, "w") as f:
            f.write(src)
        port = free_port()
        log = open(os.path.join(self.tmp, "relay.log"), "w+")
        proc = subprocess.Popen(["/usr/bin/perl", script, f"127.0.0.1:{port}", f"localhost:{port}"],
                                stdout=log, stderr=log, start_new_session=True)
        self.addCleanup(lambda: os.killpg(proc.pid, signal.SIGTERM))
        for _ in range(50):
            try:
                socket.create_connection(("127.0.0.1", port), 0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        time.sleep(0.5)
        log.seek(0)
        before = log.read().count("is this relay itself")  # the readiness probes
        c = socket.create_connection(("127.0.0.1", port), 2)
        c.settimeout(5)
        self.assertEqual(c.recv(1), b"", "the self-dial was not closed")
        c.close()
        time.sleep(0.5)
        log.seek(0)
        text = log.read()
        self.assertIn("is this relay itself", text)
        self.assertEqual(text.count("is this relay itself") - before, 1, "the relay looped")

    def test_refuses_out_of_range_ports_and_octets(self):
        self.write_client()
        self.ferry("forwarder", "install", "--listen", "127.0.0.1:70000", rc=2)
        self.ferry("forwarder", "install", "--listen", "127.0.0.999:18090", rc=2)
        self.ferry("forwarder", "install", "--target", "example.invalid:0", rc=2)
        self.assertFalse(os.path.exists(self.plist))

    def test_install_fails_loudly_when_the_gateway_does_not_answer(self):
        self.write_client(port=free_port())  # nothing there
        out = self.install(rc=1)
        self.assertIn("did not answer", out)
        self.assertIn("forwarder.log", out)

    def test_target_flag_overrides_client_json(self):
        self.write_client(host="gateway.invalid", port=1)
        self.install("--target", f"127.0.0.1:{self.gw_port}")
        d = plistlib.load(open(self.plist, "rb"))
        self.assertEqual(d["ProgramArguments"][3], f"127.0.0.1:{self.gw_port}")

    def test_bad_subcommand(self):
        out = self.ferry("forwarder", "bogus", rc=2)
        self.assertIn("unknown subcommand", out)


@unittest.skipUnless(DARWIN, "Local Network privacy is macOS-only")
class Detect(Base):
    def test_detect_reports_a_local_network_block(self):
        self.write_client()
        out = self.ferry("forwarder", "detect", rc=3, FERRY_LOCALNET_PROBE=self.probe_blocked)
        self.assertIn("Local Network", out)
        self.assertIn("ferry forwarder install", out)

    def test_detect_clean_when_both_reach(self):
        self.write_client()
        out = self.ferry("forwarder", "detect", rc=0)
        self.assertNotIn("is blocking", out)
        self.assertIn("not blocking", out)

    def test_detect_host_down_is_not_a_local_network_block(self):
        self.write_client(port=free_port())
        out = self.ferry("forwarder", "detect", rc=4, FERRY_LOCALNET_PROBE=self.probe_blocked)
        self.assertNotIn("is blocking", out)
        self.assertIn("not a Local Network privacy block", out)

    def test_status_shows_the_diagnosis(self):
        self.write_client()
        out = self.ferry("status", FERRY_LOCALNET_PROBE=self.probe_blocked)
        self.assertIn("privacy is blocking", out)
        self.assertIn("ferry forwarder install", out)
        self.assertIn("forwarder:", out)

    def test_status_with_a_block_and_the_forwarder_up_says_it_relays(self):
        self.write_client()
        self.fake_forwarder()
        out = self.ferry("status", FERRY_LOCALNET_PROBE=self.probe_blocked)
        self.assertIn("relays around it", out)
        self.assertNotIn("Fix: ferry forwarder install", out)

    def test_status_without_a_block_and_the_forwarder_up_drops_the_install_hint(self):
        self.write_client()
        self.fake_forwarder()
        out = self.ferry("status")
        self.assertIn("not blocking", out)
        self.assertNotIn("run: ferry forwarder install", out)

    def test_status_offline_skips_the_diagnosis(self):
        self.write_client(port=free_port())
        out = self.ferry("status", rc=None, FERRY_LOCALNET_PROBE=self.probe_blocked)
        self.assertIn("forwarder:", out)
        self.assertNotIn("privacy is blocking", out)

    def fake_runtime(self, code):
        bindir = os.path.join(self.tmp, "fakebin")
        os.makedirs(bindir, exist_ok=True)
        bun = os.path.join(bindir, "bun")
        with open(bun, "w") as f:
            f.write(f"#!/bin/sh\nexit {code}\n")
        os.chmod(bun, 0o755)
        return bindir + os.pathsep + os.environ.get("PATH", "")

    def test_the_real_probe_loop_detects_a_blocked_runtime(self):
        self.write_client()
        out = self.ferry("forwarder", "detect", rc=3, FERRY_LOCALNET_PROBE="",
                         PATH=self.fake_runtime(1))
        self.assertIn("privacy is blocking", out)
        self.assertNotIn("p=", out)

    def test_the_real_probe_loop_passes_a_runtime_that_reaches(self):
        self.write_client()
        out = self.ferry("forwarder", "detect", rc=0, FERRY_LOCALNET_PROBE="",
                         PATH=self.fake_runtime(0))
        self.assertNotIn("p=", out)

    def test_status_quiet_when_not_blocked_and_reports_forwarder_up(self):
        self.write_client()
        lport = self.fake_forwarder()
        out = self.ferry("status")
        self.assertNotIn("privacy is blocking", out)
        self.assertIn(f"forwarder:           up (127.0.0.1:{lport} -> 127.0.0.1:{self.gw_port})", out)

    def test_status_warns_when_opencode_points_at_a_dead_forwarder(self):
        self.write_client()
        lport = free_port()
        oc = os.path.join(self.home, ".config", "opencode")
        os.makedirs(oc)
        with open(os.path.join(oc, "opencode.json"), "w") as f:
            json.dump({"provider": {"ferry": {"options": {"baseURL": f"http://127.0.0.1:{lport}/v1"}}}}, f)
        out = self.ferry("status")
        self.assertIn(f"opencode is wired to http://127.0.0.1:{lport}", out)
        self.assertIn("not answering", out)


class Wiring(Base):
    """ferry opencode / ferry claude use the relay when it relays to the same
    gateway and answers; otherwise the LAN host, as before."""

    def opencode(self, *extra):
        cfg = os.path.join(self.tmp, "opencode.json")
        xdg = {k: os.path.join(self.tmp, k.lower()) for k in ("XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME")}
        for v in xdg.values():
            os.makedirs(v, exist_ok=True)
        out = self.ferry("opencode", "--host", "127.0.0.1", "--port", str(self.gw_port),
                         "--config", cfg, "--no-install", "--no-tui-config", *extra, **xdg)
        base = json.load(open(cfg))["provider"]["ferry"]["options"]["baseURL"]
        return base, out

    def claude(self, *extra):
        out = self.ferry("claude", "--host", "127.0.0.1", "--port", str(self.gw_port), *extra)
        cj = json.load(open(os.path.join(self.fdir, "claude.json")))
        rc = open(os.path.join(self.home, ".zshrc")).read()
        return cj, rc, out

    def test_opencode_uses_the_forwarder_when_up(self):
        self.write_client()
        lport = self.fake_forwarder()
        base, out = self.opencode()
        self.assertEqual(base, f"http://127.0.0.1:{lport}/v1")
        self.assertIn("forwarder", out)

    def test_opencode_direct_when_forwarder_down(self):
        self.write_client()
        self.fake_forwarder(up=False)
        base, _ = self.opencode()
        self.assertEqual(base, f"http://127.0.0.1:{self.gw_port}/v1")

    def test_opencode_direct_when_forwarder_targets_another_gateway(self):
        self.write_client()
        self.fake_forwarder(target_port=free_port())
        base, _ = self.opencode()
        self.assertEqual(base, f"http://127.0.0.1:{self.gw_port}/v1")

    def test_opencode_no_forwarder_flag(self):
        self.write_client()
        self.fake_forwarder()
        base, _ = self.opencode("--no-forwarder")
        self.assertEqual(base, f"http://127.0.0.1:{self.gw_port}/v1")

    def test_opencode_without_a_plist_is_unchanged(self):
        self.write_client()
        base, out = self.opencode()
        self.assertEqual(base, f"http://127.0.0.1:{self.gw_port}/v1")
        self.assertNotIn("forwarder", out)

    def test_claude_uses_the_forwarder_when_up(self):
        self.write_client()
        lport = self.fake_forwarder()
        cj, rc, out = self.claude()
        self.assertEqual((cj["host"], str(cj["port"])), ("127.0.0.1", str(lport)))
        self.assertIn(f"http://127.0.0.1:{lport}", rc)
        self.assertNotIn(f"http://127.0.0.1:{self.gw_port}", rc)

    def test_claude_no_forwarder_flag_and_down(self):
        self.write_client()
        self.fake_forwarder()
        cj, _, _ = self.claude("--no-forwarder")
        self.assertEqual(str(cj["port"]), str(self.gw_port))
        os.remove(self.plist)
        cj, _, _ = self.claude()
        self.assertEqual(str(cj["port"]), str(self.gw_port))

    def test_claude_direct_when_the_plist_exists_but_the_relay_is_dead(self):
        self.write_client()
        self.fake_forwarder(up=False)
        cj, rc, out = self.claude()
        self.assertEqual(str(cj["port"]), str(self.gw_port))
        self.assertIn(f"http://127.0.0.1:{self.gw_port}", rc)
        self.assertNotIn("localhost forwarder", out)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""The local server's snapshot cache settings and the window peers are told.

Inkling saves whole-chat snapshots (mlx-vlm's checkpoint strategy), and
mlx-vlm keeps 2 by default, so two chats taking turns reread each other in
full. These settings reach the server as env (mlx-vlm reads APC_* itself):

  LOCAL_ORCH_CHECKPOINT_ENTRIES   -> APC_CHECKPOINT_ENTRIES
  LOCAL_ORCH_CHECKPOINT_INTERVAL  -> APC_CHECKPOINT_INTERVAL_TOKENS (0 = off)
  LOCAL_ORCH_APC_MEMORY_GB        -> APC_MEMORY_MAX_GB

All empty by default, which leaves mlx-vlm's own values. LOCAL_ORCH_PEER_WINDOW
sets the window GET /v1/ferry/info reports (FERRY_LOCAL_WINDOW), defaulting to
LOCAL_ORCH_MAX_KV, so a bigger server window need not change peers' limits.

The launch functions run from the BUILT ferry with nohup and the port and log
helpers stubbed, so nothing starts and the live host is untouched.

Run:  python3 lib/ferry-snapshot-slots.test.py
"""
import os
import re
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = os.path.join(ROOT, "lib", "ferry-core.zsh")
APC_VARS = ("APC_CHECKPOINT_ENTRIES", "APC_CHECKPOINT_INTERVAL_TOKENS", "APC_MEMORY_MAX_GB")
SETTINGS = ("LOCAL_ORCH_CHECKPOINT_ENTRIES", "LOCAL_ORCH_CHECKPOINT_INTERVAL",
            "LOCAL_ORCH_APC_MEMORY_GB", "LOCAL_ORCH_PEER_WINDOW")


def read(rel):
    with open(os.path.join(ROOT, rel)) as f:
        return f.read()


def fn(src, name):
    m = re.search(r"^%s\(\) \{\n.*?^\}$" % re.escape(name), src, re.S | re.M)
    assert m, "%s not found" % name
    return m.group(0)


def clean_env(**extra):
    env = {"PATH": os.environ["PATH"]}
    env.update(extra)
    return env


def wait_done(out):
    """The launch backgrounds nohup (& disown), so wait for the stub's marker."""
    for _ in range(200):
        if os.path.exists(out + ".done"):
            return
        time.sleep(0.05)
    raise AssertionError("the launch never reached nohup")


def core_settings(home, **env):
    """Source the real ferry-core.zsh (secrets.env included) and print the settings."""
    script = 'source "%s" >/dev/null 2>&1; print -r -- "%s"' % (
        CORE, " ".join("[${%s}]" % v for v in SETTINGS + ("LOCAL_ORCH_MAX_KV",)))
    r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True,
                       timeout=60, env=clean_env(HOME=home, **env))
    return r.stdout.split(), r


class TestDefaults(unittest.TestCase):
    def test_settings_default_empty_and_the_window_is_unchanged(self):
        with tempfile.TemporaryDirectory() as home:
            out, r = core_settings(home)
        self.assertEqual(out, ["[]", "[]", "[]", "[]", "[65536]"], r.stderr)

    def test_secrets_env_sets_them(self):
        # secrets.env is sourced after the defaults (ferry-core.zsh), so a host
        # keeps its own values there. Control: the run above, with no file.
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".config", "ferry"))
            with open(os.path.join(home, ".config", "ferry", "secrets.env"), "w") as f:
                f.write("LOCAL_ORCH_MAX_KV=131072\nLOCAL_ORCH_CHECKPOINT_ENTRIES=8\n"
                        "LOCAL_ORCH_CHECKPOINT_INTERVAL=0\nLOCAL_ORCH_APC_MEMORY_GB=16\n"
                        "LOCAL_ORCH_PEER_WINDOW=65536\n")
            out, r = core_settings(home)
        self.assertEqual(out, ["[8]", "[0]", "[16]", "[65536]", "[131072]"], r.stderr)

    def test_the_shell_env_sets_them(self):
        with tempfile.TemporaryDirectory() as home:
            out, r = core_settings(home, LOCAL_ORCH_CHECKPOINT_ENTRIES="4",
                                   LOCAL_ORCH_CHECKPOINT_INTERVAL="0")
        self.assertEqual(out[:3], ["[4]", "[0]", "[]"], r.stderr)


class TestLaunch(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = read("ferry")
        cls.launch = fn(cls.src, "_ferry_launch_local_ondemand")
        cls.front = fn(cls.src, "_ferry_launch_front")

    def run_launch(self, *extra):
        """The server's env and argv when the supervisor is launched with these settings."""
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "out")
            script = "\n".join([
                'APP_DIR="%s"; LOCAL_IDLE_SECS=300; LOCAL_START_TIMEOUT=600' % d,
                "_ferry_free_port() { : }", "_ferry_reset_log() { : }",
                # nohup is the launch: record what the supervisor and its server inherit
                'nohup() { env | grep "^APC_" > "%s"; print -r -- "ARGV $*" >> "%s"; : > "%s.done" }' % (out, out, out),
                self.launch,
                '_ferry_launch_local_ondemand local-orch 18192 18193 "%s/l" "%s/b" model draft "" 131072 4 512 5 %s'
                % (d, d, " ".join('"%s"' % x for x in extra)),
                "wait",
            ])
            r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True,
                               timeout=30, env=clean_env())
            self.assertEqual(r.returncode, 0, r.stderr)
            wait_done(out)
            with open(out) as f:
                lines = f.read().splitlines()
        env = dict(l.split("=", 1) for l in lines if not l.startswith("ARGV "))
        argv = next(l for l in lines if l.startswith("ARGV "))
        return env, argv, r.stdout

    def test_set_values_reach_the_server_env(self):
        env, argv, banner = self.run_launch("8", "0", "16")
        self.assertEqual({k: env.get(k) for k in APC_VARS},
                         {"APC_CHECKPOINT_ENTRIES": "8", "APC_CHECKPOINT_INTERVAL_TOKENS": "0",
                          "APC_MEMORY_MAX_GB": "16"})
        self.assertEqual(env.get("APC_NUM_BLOCKS"), "512")
        self.assertIn("--max-kv-size 131072", argv)
        self.assertIn("snapshots slots=8 interval=0 memory-gb=16", banner)

    def test_unset_values_leave_mlx_vlm_defaults(self):
        # Control for the test above: same launch, settings empty or absent.
        for extra in ((), ("", "", "")):
            with self.subTest(extra=extra):
                env, argv, banner = self.run_launch(*extra)
                self.assertEqual([k for k in APC_VARS if k in env], [])
                self.assertEqual(env.get("APC_ENABLED"), "1")
                self.assertIn("snapshots slots=default interval=default memory-gb=default", banner)

    def test_every_local_orch_launch_passes_the_settings(self):
        calls = [re.sub(r"\s+", " ", re.sub(r"\\\n", " ", m)) for m in
                 re.findall(r'_ferry_launch_local_ondemand "local-orch" ((?:[^\n]*\\\n)*[^\n]*)', self.src)]
        self.assertEqual(len(calls), 3, calls)  # stack, local only, reload-local
        for c in calls:
            self.assertTrue(c.rstrip().endswith(
                '"$LOCAL_DRAFT_BLOCK_ORCH" "$LOCAL_ORCH_CHECKPOINT_ENTRIES" '
                '"$LOCAL_ORCH_CHECKPOINT_INTERVAL" "$LOCAL_ORCH_APC_MEMORY_GB"'), c)

    def front_window(self, **settings):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "front"))
            open(os.path.join(d, "front", "ferry_front.py"), "w").close()
            out = os.path.join(d, "out")
            script = "\n".join(
                ['APP_DIR="%s"; FERRY_FRONT_WORKERS=1' % d,
                 "_ferry_front_python() { print -r -- /usr/bin/true }",
                 'nohup() { print -r -- "$FERRY_LOCAL_WINDOW" > "%s"; : > "%s.done" }' % (out, out)]
                + ['%s="%s"' % kv for kv in settings.items()]
                + [self.front, '_ferry_launch_front cfg 1 "%s/log"' % d, "wait"])
            r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True,
                               timeout=30, env=clean_env())
            self.assertEqual(r.returncode, 0, r.stderr)
            wait_done(out)
            with open(out) as f:
                return f.read().strip()

    def test_info_window_follows_the_server_unless_the_peer_window_is_set(self):
        self.assertEqual(self.front_window(LOCAL_ORCH_MAX_KV="131072"), "131072")
        self.assertEqual(self.front_window(LOCAL_ORCH_MAX_KV="131072", LOCAL_ORCH_PEER_WINDOW=""), "131072")
        self.assertEqual(self.front_window(LOCAL_ORCH_MAX_KV="131072", LOCAL_ORCH_PEER_WINDOW="65536"), "65536")


class TestReloadLocal(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = read("ferry")
        cls.body = fn(cls.src, "cmd_reload_local")

    def test_dispatch_and_usage(self):
        self.assertRegex(read("lib/ferry-main.zsh"), r"(?m)^  reload-local\)\s+cmd_reload_local ;;")
        self.assertIn("reload-local", read("lib/ferry-usage.zsh"))

    def test_touches_only_the_local_supervisor(self):
        code = "\n".join(l for l in self.body.splitlines() if not l.lstrip().startswith("#"))
        self.assertIn("ferry-local-ondemand-marker", code)   # refuses a stranger on the port
        self.assertIn('"inflight": 0', code)                  # waits for idle
        for other in ("_ferry_stop_litellm", "_ferry_launch_front", "litellm", "pkill"):
            self.assertNotIn(other, code)

    def run_reload(self, holder_rc, status='{"state": "stopped", "inflight": 0}'):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "calls")
            script = "\n".join([
                "CLIENT_MODE=0; LOCAL_ORCH_PORT=18192; LOCAL_ORCH_BACKEND_PORT=18193",
                "FERRY_RELOAD_LOCAL_WAIT=0",
                "_ferry_port_holder() { print -r -- 'PID 1: other'; return %d }" % holder_rc,
                "curl() { print -r -- '%s' }" % status,
                "lsof() { print -r -- 999999 }", "kill() { print -r -- \"kill $*\" >> %s; [[ $1 == -TERM ]] }" % log,
                "sleep() { : }",
                '_ferry_launch_local_ondemand() { print -r -- "launch $*" >> %s }' % log,
                "_ferry_wait_http() { : }",
                self.body, "cmd_reload_local"])
            r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True,
                               timeout=30, env=clean_env())
            calls = open(log).read() if os.path.exists(log) else ""
        return r, calls

    def test_relaunches_an_idle_supervisor(self):
        r, calls = self.run_reload(0)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("kill -TERM 999999", calls)
        self.assertIn("launch local-orch 18192 18193", calls)

    def test_refuses_without_ferry_supervisor_or_when_busy(self):
        for rc, status in ((1, None), (2, None), (0, '{"state": "running", "inflight": 1}')):
            with self.subTest(rc=rc, status=status):
                r, calls = self.run_reload(rc, *(status,) if status else ())
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertNotIn("kill", calls)
                self.assertNotIn("launch", calls)


if __name__ == "__main__":
    unittest.main()

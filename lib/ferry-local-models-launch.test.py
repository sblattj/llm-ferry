#!/usr/bin/env python3
"""The zsh side of several local models (LOCAL_EXTRA_MODELS).

Run:  python3 lib/ferry-local-models-launch.test.py

Functions run from the BUILT ferry in `zsh -f` with nohup and the port and log
helpers stubbed (the pattern of lib/ferry-snapshot-slots.test.py), so nothing
starts, no live port is touched, and the host stays as it is. Covered: the
registry defaults and the validator's errors; the default launch is identical
to v1.60.0's (argv, APC env and printed text, against the base commit's ferry
and a hard-coded capture); extra models launch with their own bin, ports, APC
env and guard flags, with no APC leak between launches; reload-local restarts
the extras; `ferry down` and the relay cover the extra ports; `ferry
local-models` (table and --yaml); and a hyphenated LOCAL_ORCH_NAME
(inkling-mini) in the validator, guard flags, banner, table and --yaml.
"""
import os
import re
import shutil
import subprocess
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = os.path.join(ROOT, "lib", "ferry-core.zsh")
BASE = "4f1d2cb"  # v1.60.0

PORTS = ("PORT=8090 SHARE_PORT=8095 HF_PORT=8096 PROXY_PORT=8097 LOCAL_ORCH_PORT=8092 "
         "SCHEMATRON_PORT=8094 RELAY_PORT=8098 VNC_PORT=8099")
HELPERS = ("_ferry_local_ram_budget", "_ferry_local_var", "_ferry_local_models_check",
           "_ferry_local_extra_names", "_ferry_local_extra_ports", "_ferry_local_banner_lines",
           "_ferry_local_start_orch_guarded", "_ferry_local_start_extra", "_ferry_local_start_all",
           "_ferry_local_wait_extras", "_ferry_local_stop_supervisor", "_ferry_local_reload_extras",
           "_ferry_local_probe", "_ferry_local_yaml_stanza", "cmd_local_models")


def read(rel):
    with open(os.path.join(ROOT, rel)) as f:
        return f.read()


def fn(src, name):
    m = re.search(r"^%s\(\) \{\n.*?^\}$" % re.escape(name), src, re.S | re.M)
    assert m, "%s not found" % name
    return m.group(0)


def zsh(script, timeout=60, **env):
    e = {"PATH": os.environ["PATH"]}
    e.update(env)
    return subprocess.run(["zsh", "-f", "-c", script], capture_output=True, text=True,
                          timeout=timeout, env=e)


def wait_files(paths):
    """The launch backgrounds nohup (&!), so wait for each stub's marker."""
    for _ in range(200):
        if all(os.path.exists(p + ".done") for p in paths):
            return
        time.sleep(0.05)
    raise AssertionError("the launch never reached nohup: %s" % paths)


# nohup stub: one capture file per supervisor port, so two launches never mix.
NOHUP = r'''nohup() {
  local i=${@[(ie)--port]} p
  p=${@[i+1]}
  { env | grep "^APC_" | sort; print -r -- "ARGV $*" } > "$OUT.$p"
  : > "$OUT.$p.done"
}'''


def parse_capture(path):
    with open(path) as f:
        lines = f.read().splitlines()
    env = dict(l.split("=", 1) for l in lines if not l.startswith("ARGV "))
    argv = next(l for l in lines if l.startswith("ARGV "))[5:]
    return env, argv


class TestRegistry(unittest.TestCase):
    def core(self, home, *names, **env):
        script = 'source "%s" >/dev/null 2>&1; print -r -- %s' % (
            CORE, " ".join('"[${%s}]"' % n for n in names))
        r = zsh(script, HOME=home, **env)
        return r.stdout.split(), r

    def test_defaults(self):
        with tempfile.TemporaryDirectory() as home:
            out, r = self.core(home, "LOCAL_ORCH_NAME", "LOCAL_EXTRA_MODELS", "LOCAL_ORCH_GB",
                               "LOCAL_RAM_BUDGET_GB", "LOCAL_GUARD_DIR")
        self.assertEqual(out, ["[inkling]", "[]", "[36]", "[]",
                               "[%s/.local/state/llm-ferry/local-guard]" % home], r.stderr)

    def test_secrets_env_sets_them(self):
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, ".config", "ferry"))
            with open(os.path.join(home, ".config", "ferry", "secrets.env"), "w") as f:
                f.write("LOCAL_EXTRA_MODELS=qwen\nLOCAL_RAM_BUDGET_GB=64\n")
            out, r = self.core(home, "LOCAL_EXTRA_MODELS", "LOCAL_RAM_BUDGET_GB")
        self.assertEqual(out, ["[qwen]", "[64]"], r.stderr)


class TestValidator(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        src = read("ferry")
        cls.funcs = "\n".join(fn(src, n) for n in HELPERS)
        cls.tmp = tempfile.mkdtemp(prefix="ferry-local-check-")
        cls.qbin = os.path.join(cls.tmp, "qbin")
        os.makedirs(cls.qbin)
        with open(os.path.join(cls.qbin, "mlx_vlm.server"), "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(os.path.join(cls.qbin, "mlx_vlm.server"), 0o755)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def check(self, **settings):
        base = {"LOCAL_ORCH_NAME": "inkling", "LOCAL_ORCH_GB": "36", "LOCAL_RAM_BUDGET_GB": "40",
                "LOCAL_EXTRA_MODELS": "qwen", "LOCAL_QWEN_MODEL": "org/Qwen", "LOCAL_QWEN_PORT": "18102",
                "LOCAL_QWEN_BACKEND_PORT": "18103", "LOCAL_QWEN_GB": "20", "LOCAL_QWEN_BIN": self.qbin}
        base.update(settings)
        assign = "\n".join("%s='%s'" % kv for kv in base.items() if kv[1] is not None)
        r = zsh("set -eu\n%s\n%s\n%s\n_ferry_local_models_check; print -r -- CHECK-OK"
                % (PORTS, assign, self.funcs))
        return r.returncode, r.stderr

    def test_a_valid_config_and_an_empty_one_pass(self):
        self.assertEqual(self.check(), (0, ""))
        self.assertEqual(self.check(LOCAL_EXTRA_MODELS=""), (0, ""))
        self.assertEqual(self.check(LOCAL_QWEN_BIN=None), (0, ""))  # unset under set -u

    def assertFails(self, needle, **settings):
        rc, err = self.check(**settings)
        self.assertEqual(rc, 1, err)
        self.assertIn(needle, err)

    def test_bad_names(self):
        self.assertFails("'Qwen' is not a valid name", LOCAL_EXTRA_MODELS="Qwen")
        self.assertFails("'q-w' is not a valid name", LOCAL_EXTRA_MODELS="q-w")
        self.assertFails("lists 'qwen' twice", LOCAL_EXTRA_MODELS="qwen qwen")
        self.assertFails("lane local-inkling is already the built-in model", LOCAL_EXTRA_MODELS="qwen inkling")
        self.assertFails("lane local-orch is already the built-in model", LOCAL_EXTRA_MODELS="orch")
        self.assertFails("LOCAL_ORCH_NAME 'Ink' must be", LOCAL_ORCH_NAME="Ink")

    def test_a_hyphenated_orch_name_is_valid(self):
        for name in ("inkling-mini", "ink2-mini-4bit", "inkling"):
            with self.subTest(name=name):
                self.assertEqual(self.check(LOCAL_ORCH_NAME=name), (0, ""))
        # extra names keep [a-z0-9]+: they become LOCAL_<K>_* variable names
        self.assertFails("'qwen-mini' is not a valid name", LOCAL_EXTRA_MODELS="qwen-mini")

    def test_bad_orch_names(self):
        for name in ("Inkling", "inkling-", "-x", "inkling_mini", "inkling--mini", "inkling mini", ""):
            with self.subTest(name=name):
                self.assertFails("LOCAL_ORCH_NAME '%s' must be lower-case letters and digits, "
                                 "words joined by single hyphens" % name, LOCAL_ORCH_NAME=name)

    def test_missing_required_settings(self):
        for v in ("MODEL", "PORT", "BACKEND_PORT", "GB"):
            with self.subTest(v=v):
                self.assertFails("local-qwen: LOCAL_QWEN_%s is not set" % v, **{"LOCAL_QWEN_" + v: None})

    def test_port_collisions(self):
        for p in ("8090", "8091", "8092", "8093", "8094", "8095", "8096", "8097", "8098", "8100"):
            with self.subTest(port=p):
                self.assertFails("LOCAL_QWEN_PORT :%s collides with ferry itself" % p, LOCAL_QWEN_PORT=p)
        self.assertFails("LOCAL_QWEN_BACKEND_PORT :18102 collides with LOCAL_QWEN_PORT",
                         LOCAL_QWEN_BACKEND_PORT="18102")
        self.assertFails("LOCAL_GEMMA_PORT :18103 collides with LOCAL_QWEN_BACKEND_PORT",
                         LOCAL_EXTRA_MODELS="qwen gemma", LOCAL_GEMMA_MODEL="org/G", LOCAL_GEMMA_PORT="18103",
                         LOCAL_GEMMA_BACKEND_PORT="18105", LOCAL_GEMMA_GB="10")
        self.assertFails("LOCAL_QWEN_PORT 'abc' is not a port number", LOCAL_QWEN_PORT="abc")

    def test_a_model_over_the_budget(self):
        self.assertFails("local-qwen needs 41 GB, more than the 40 GB budget", LOCAL_QWEN_GB="41")
        self.assertFails("local-inkling needs 50 GB, more than the 40 GB budget", LOCAL_ORCH_GB="50")
        self.assertFails("LOCAL_QWEN_GB must be a number", LOCAL_QWEN_GB="lots")
        # control: exactly the budget fits
        self.assertEqual(self.check(LOCAL_QWEN_GB="40", LOCAL_ORCH_GB="40"), (0, ""))
        # without extras the guard is off, so the orch size is not held to the budget
        self.assertEqual(self.check(LOCAL_EXTRA_MODELS="", LOCAL_ORCH_GB="50"), (0, ""))

    def test_a_bin_without_mlx_vlm_server(self):
        self.assertFails("LOCAL_QWEN_BIN has no executable mlx_vlm.server",
                         LOCAL_QWEN_BIN=os.path.join(self.tmp, "nope"))

    def test_the_budget_defaults_to_60_percent_of_ram(self):
        r = zsh("set -eu\n%s\nLOCAL_RAM_BUDGET_GB=''\n%s\n"
                "sysctl() { print -r -- 137438953472 }\n_ferry_local_ram_budget" % (PORTS, self.funcs))
        self.assertEqual(r.stdout.strip(), "76", r.stderr)  # 128 GiB * 0.6, rounded down


class LaunchHarness(unittest.TestCase):
    def run_fn(self, src, call, env_lines=(), funcs=("_ferry_launch_local_ondemand",), ports=()):
        """Run <call> with these functions from <src>; return captures keyed by port."""
        d = tempfile.mkdtemp(prefix="ferry-local-launch-")
        self.addCleanup(shutil.rmtree, d, True)
        out = os.path.join(d, "cap")
        script = "\n".join(
            ["set -eu", 'APP_DIR=/app; LOCAL_IDLE_SECS=300; LOCAL_START_TIMEOUT=600; D="%s"; OUT="%s"' % (d, out),
             "LOG_DIR=$D; LOCAL_GUARD_DIR=$D/guard; LOCAL_MAX_KV=131072; LOCAL_MAX_SEQS=4", PORTS]
            + list(env_lines)
            + ["_ferry_free_port() { : }", "_ferry_reset_log() { : }", NOHUP]
            + [fn(src, f) for f in funcs]
            + [call, 'print -r -- "CALLER-APC [$(env | grep ^APC_ | tr \'\\n\' \' \')]"'])
        r = zsh(script)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        caps = [out + "." + str(p) for p in ports]
        wait_files(caps)
        return {p: parse_capture(c) for p, c in zip(ports, caps)}, r.stdout.replace(d, "{d}"), d


DEFAULT_CALLS = (
    # the stack's defaults (core values), and every setting filled in
    ('local-orch 18192 18193 "$D/sup.log" "$D/srv.log" lmstudio-community/Inkling-2-Mini-MLX-4bit '
     '/x/drafters/Inkling-2-Mini-DSpark "" 65536 4 512 5 "" "" ""'),
    'local-orch 18192 18193 "$D/sup.log" "$D/srv.log" org/Model /d/draft 4 65536 4 512 5 8 0 16',
    'local-orch 18192 18193 "$D/sup.log" "$D/srv.log" org/Model "" "" "" "" ""',
)

# Captured from v1.60.0's ferry (4f1d2cb) for DEFAULT_CALLS[1]; {py} is python3's path.
EXPECTED_V1_60_ARGV = (
    "{py} /app/front/ferry_local_ondemand.py --port 18192 --backend-port 18193 --idle-secs 300 "
    "--start-timeout 600 --model-id org/Model --backend-log {d}/srv.log "
    "--marker ferry-local-ondemand-marker -- mlx_vlm.server --model org/Model --host 127.0.0.1 "
    "--port 18193 --draft-model /d/draft --draft-block-size 5 --kv-bits 4 --max-kv-size 65536 --max-num-seqs 4")
EXPECTED_V1_60_ENV = {"APC_ENABLED": "1", "APC_NUM_BLOCKS": "512", "APC_CHECKPOINT_ENTRIES": "8",
                      "APC_CHECKPOINT_INTERVAL_TOKENS": "0", "APC_MEMORY_MAX_GB": "16"}
EXPECTED_V1_60_BANNER = """>>> [local-orch] org/Model  (on demand)
        port   :18192 -> mlx_vlm.server on 127.0.0.1:18193 when a request arrives
        idle   stops after 300s with nothing in flight (FERRY_LOCAL_IDLE_SECS)
        start  bounded at 600s (FERRY_LOCAL_START_TIMEOUT)
        draft=/d/draft block=5  KV gov kv-bits=4 max-kv=65536 seqs=4 apc-blocks=512
        snapshots slots=8 interval=0 memory-gb=16
        log    {d}/sup.log (supervisor), {d}/srv.log (server)
"""


class TestDefaultLaunchIsV1_60(LaunchHarness):
    """LOCAL_EXTRA_MODELS empty: the launch is byte-for-byte v1.60.0's."""

    @classmethod
    def setUpClass(cls):
        cls.new = read("ferry")
        r = subprocess.run(["git", "-C", ROOT, "show", "%s:ferry" % BASE], capture_output=True, text=True)
        cls.base = r.stdout if r.returncode == 0 else None
        cls.py = subprocess.run(["zsh", "-f", "-c", "command -v python3"], capture_output=True,
                                text=True, env={"PATH": os.environ["PATH"]}).stdout.strip()

    def launch(self, src, args):
        caps, out, d = self.run_fn(src, "_ferry_launch_local_ondemand " + args, ports=(18192,))
        env, argv = caps[18192]
        banner = "\n".join(l for l in out.splitlines() if not l.startswith("CALLER-APC"))
        return env, argv.replace(d, "{d}"), banner

    def test_same_argv_env_and_text_as_the_base_commit(self):
        if self.base is None:
            self.skipTest("base commit %s not in this clone; the hard-coded capture still runs" % BASE)
        for args in DEFAULT_CALLS:
            with self.subTest(args=args):
                self.assertEqual(self.launch(self.new, args), self.launch(self.base, args))

    def test_same_as_the_hard_coded_v1_60_capture(self):
        env, argv, banner = self.launch(self.new, DEFAULT_CALLS[1])
        self.assertEqual(argv, EXPECTED_V1_60_ARGV.format(py=self.py, d="{d}"))
        self.assertEqual(env, EXPECTED_V1_60_ENV)
        self.assertEqual(banner + "\n", EXPECTED_V1_60_BANNER)

    def test_the_default_call_sites_are_unchanged(self):
        # stack, local only, reload-local: the literal default calls match v1.60.0's.
        def calls(src):
            return [re.sub(r"\s+", " ", re.sub(r"\\\n", " ", m)).strip() for m in
                    re.findall(r'_ferry_launch_local_ondemand "local-orch" ((?:[^\n]*\\\n)*[^\n]*)', src)]
        if self.base is None:
            self.skipTest("base commit %s not in this clone" % BASE)
        self.assertEqual(calls(self.new), calls(self.base))
        self.assertEqual(len(calls(self.new)), 3)
        up = fn(self.new, "cmd_up")
        self.assertIn('if [[ -n "${LOCAL_EXTRA_MODELS:-}" ]]; then\n      _ferry_local_start_all || exit 1\n    else', up)


class TestExtrasLaunch(LaunchHarness):
    CONFIG = (
        "LOCAL_EXTRA_MODELS='qwen gemma'; LOCAL_RAM_BUDGET_GB=40; LOCAL_ORCH_NAME=inkling; LOCAL_ORCH_GB=36",
        "LOCAL_ORCH_PORT=18192; LOCAL_ORCH_BACKEND_PORT=18193; LOCAL_ONDEMAND_LOG=$D/o.log; LOCAL_ORCH_LOG=$D/ob.log",
        "LOCAL_MODEL_ORCH=org/Inkling; LOCAL_DRAFT_ORCH=/d/draft; LOCAL_DRAFT_BLOCK_ORCH=5",
        "LOCAL_ORCH_KV_BITS=''; LOCAL_ORCH_MAX_KV=65536; LOCAL_ORCH_MAX_SEQS=4; LOCAL_ORCH_APC_BLOCKS=512",
        "LOCAL_ORCH_CHECKPOINT_ENTRIES=8; LOCAL_ORCH_CHECKPOINT_INTERVAL=0; LOCAL_ORCH_APC_MEMORY_GB=16",
        "LOCAL_QWEN_MODEL=org/Qwen; LOCAL_QWEN_PORT=18202; LOCAL_QWEN_BACKEND_PORT=18203; LOCAL_QWEN_GB=20",
        "LOCAL_QWEN_BIN=/opt/mlx-next/bin; LOCAL_QWEN_APC_BLOCKS=256; LOCAL_QWEN_CHECKPOINT_ENTRIES=4",
        "LOCAL_QWEN_KV_BITS=8",
        "LOCAL_GEMMA_MODEL=org/Gemma; LOCAL_GEMMA_PORT=18302; LOCAL_GEMMA_BACKEND_PORT=18303; LOCAL_GEMMA_GB=10",
        "LOCAL_GEMMA_MAX_KV=32768",
    )

    @classmethod
    def setUpClass(cls):
        cls.src = read("ferry")

    def test_each_model_gets_its_bin_ports_env_and_guard(self):
        caps, out, d = self.run_fn(self.src, "_ferry_local_start_all", self.CONFIG,
                                   funcs=("_ferry_launch_local_ondemand",) + HELPERS,
                                   ports=(18192, 18202, 18302))
        guard = d + "/guard"
        (oenv, oargv), (qenv, qargv), (genv, gargv) = caps[18192], caps[18202], caps[18302]
        # local-orch: its usual launch plus the guard
        self.assertIn("--marker ferry-local-ondemand-marker --name inkling --ram-guard-dir %s "
                      "--ram-gb 36 --ram-budget-gb 40 -- mlx_vlm.server --model org/Inkling" % guard, oargv)
        self.assertEqual(oenv, EXPECTED_V1_60_ENV)
        # local-qwen: its own bin, ports, env and guard entry
        self.assertIn("--port 18202 --backend-port 18203 ", qargv)
        self.assertIn("--model-id org/Qwen --backend-log %s/local-qwen-18203.log" % d, qargv)
        self.assertIn("--name qwen --ram-guard-dir %s --ram-gb 20 --ram-budget-gb 40 "
                      "-- /opt/mlx-next/bin/mlx_vlm.server --model org/Qwen --host 127.0.0.1 --port 18203 "
                      "--kv-bits 8 --max-kv-size 131072 --max-num-seqs 4" % guard, qargv)
        self.assertNotIn("--draft-model", qargv)
        self.assertEqual(qenv, {"APC_ENABLED": "1", "APC_NUM_BLOCKS": "256", "APC_CHECKPOINT_ENTRIES": "4"})
        # local-gemma: PATH's mlx_vlm.server, its own window, no APC_* from either launch before it
        self.assertIn("--name gemma --ram-guard-dir %s --ram-gb 10 --ram-budget-gb 40 "
                      "-- mlx_vlm.server --model org/Gemma --host 127.0.0.1 --port 18303 "
                      "--max-kv-size 32768 --max-num-seqs 4" % guard, gargv)
        self.assertEqual(genv, {"APC_ENABLED": "1"})
        # and nothing reached the calling shell
        self.assertIn("CALLER-APC []", out)
        self.assertIn(">>> [local-qwen] org/Qwen  (on demand)", out)
        self.assertIn("bin    /opt/mlx-next/bin/mlx_vlm.server", out)
        self.assertTrue(os.path.isdir(guard))

    def test_a_bad_config_stops_up_before_anything_is_stopped(self):
        up = fn(self.src, "cmd_up")
        check = up.find('  if [[ "$LAUNCH_MODE" == "stack" && -n "${LOCAL_EXTRA_MODELS:-}" ]]; then\n'
                        '    _ferry_local_models_check || exit 1\n  fi')
        self.assertNotEqual(check, -1, "the stack check is missing from cmd_up")
        self.assertEqual(up.count("_ferry_local_models_check"), 1)
        for teardown in ('_ferry_stop_litellm "$target_port"', '_ferry_free_port "$target_port"',
                         '_ferry_free_port "$LOCAL_ORCH_PORT"'):
            with self.subTest(teardown=teardown):
                self.assertLess(check, up.index(teardown))

    def test_a_hyphenated_orch_name_is_its_guard_name(self):
        caps, out, d = self.run_fn(self.src, "_ferry_local_start_all",
                                   self.CONFIG + ("LOCAL_ORCH_NAME=inkling-mini",),
                                   funcs=("_ferry_launch_local_ondemand",) + HELPERS,
                                   ports=(18192, 18202, 18302))
        self.assertIn("--marker ferry-local-ondemand-marker --name inkling-mini --ram-guard-dir %s/guard "
                      "--ram-gb 36 --ram-budget-gb 40 -- mlx_vlm.server" % d, caps[18192][1])
        self.assertIn("--name qwen --ram-guard-dir", caps[18202][1])

    def test_the_banner_with_a_hyphenated_orch_name(self):
        r = zsh("\n".join(["set -eu", PORTS, "D=/x"] + list(self.CONFIG) + ["LOCAL_ORCH_NAME=inkling-mini"]
                          + [fn(self.src, n) for n in HELPERS] + ["_ferry_local_banner_lines"]))
        self.assertEqual(r.stdout.splitlines(), [
            "   local-inkling-mini GPU     same server as local-orch",
            "   local-qwen   GPU     org/Qwen, loaded on demand",
            "   local-gemma  GPU     org/Gemma, loaded on demand"], r.stderr)

    def test_the_stack_banner_lists_each_extra(self):
        r = zsh("\n".join(["set -eu", PORTS, "D=/x"] + list(self.CONFIG)
                          + [fn(self.src, n) for n in HELPERS] + ["_ferry_local_banner_lines"]))
        self.assertEqual(r.stdout.splitlines(), [
            "   local-inkling GPU     same server as local-orch",
            "   local-qwen   GPU     org/Qwen, loaded on demand",
            "   local-gemma  GPU     org/Gemma, loaded on demand"], r.stderr)


class TestReloadAndDown(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = read("ferry")

    def run_reload(self, extra_env, holder_rc=0):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "calls")
            script = "\n".join([
                "CLIENT_MODE=0; LOCAL_ORCH_PORT=18192; LOCAL_ORCH_BACKEND_PORT=18193; FERRY_RELOAD_LOCAL_WAIT=0",
                "LOCAL_ORCH_NAME=inkling; LOCAL_ORCH_GB=36; LOCAL_RAM_BUDGET_GB=40; LOCAL_GUARD_DIR=%s/g" % d,
                "LOG_DIR=%s; LOCAL_MAX_KV=131072; LOCAL_MAX_SEQS=4" % d,
                "PORT=8090 SHARE_PORT=8095 HF_PORT=8096 PROXY_PORT=8097 SCHEMATRON_PORT=8094 RELAY_PORT=8098",
                extra_env,
                "_ferry_port_holder() { print -r -- 'PID 1: other'; return %d }" % holder_rc,
                "curl() { print -r -- '{\"state\": \"stopped\", \"inflight\": 0}' }",
                "lsof() { print -r -- 999999 }",
                "kill() { print -r -- \"kill $*\" >> %s; [[ $1 == -TERM ]] }" % log,
                "sleep() { : }",
                '_ferry_launch_local_ondemand() { print -r -- "launch $*" >> %s }' % log,
                "_ferry_wait_http() { : }",
                fn(self.src, "cmd_reload_local")] + [fn(self.src, n) for n in HELPERS]
                + ["cmd_reload_local"])
            r = zsh(script)
            calls = ""
            if os.path.exists(log):
                with open(log) as f:
                    calls = f.read()
        return r, calls.replace(d, "{d}")

    QWEN = ("LOCAL_EXTRA_MODELS=qwen; LOCAL_QWEN_MODEL=org/Qwen; LOCAL_QWEN_PORT=18202; "
            "LOCAL_QWEN_BACKEND_PORT=18203; LOCAL_QWEN_GB=20")

    def test_reload_local_restarts_the_extras_under_the_guard(self):
        r, calls = self.run_reload(self.QWEN)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        launches = [l for l in calls.splitlines() if l.startswith("launch ")]
        self.assertEqual(len(launches), 2, calls)
        self.assertTrue(launches[0].startswith("launch local-orch 18192 18193"), launches[0])
        self.assertTrue(launches[0].endswith(" inkling 36 {d}/g 40"), launches[0])
        self.assertTrue(launches[1].startswith("launch local-qwen 18202 18203"), launches[1])
        self.assertTrue(launches[1].endswith(" qwen 20 {d}/g 40"), launches[1])
        self.assertEqual(calls.count("kill -TERM 999999"), 2)

    def test_reload_local_without_extras_is_unchanged(self):
        r, calls = self.run_reload("")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        launches = [l for l in calls.splitlines() if l.startswith("launch ")]
        self.assertEqual(len(launches), 1, calls)
        self.assertNotIn("inkling", launches[0])
        self.assertEqual(calls.count("kill -TERM"), 1)

    def test_reload_local_with_a_bad_config_touches_nothing(self):
        r, calls = self.run_reload(self.QWEN + "; LOCAL_QWEN_PORT=8090")
        self.assertEqual(r.returncode, 1, r.stdout)
        self.assertIn("collides with ferry itself", r.stderr)
        self.assertEqual(calls, "")

    def test_down_and_the_relay_cover_the_extra_ports(self):
        self.assertIn("for _p in $(_ferry_local_extra_ports); do", fn(self.src, "cmd_down"))
        self.assertIn("for _xp in $(_ferry_local_extra_ports); do", fn(self.src, "cmd_relay"))
        r = zsh("set -eu\n%s\n%s\n%s\n_ferry_local_extra_ports" % (
            "LOCAL_EXTRA_MODELS='qwen Bad gemma'; LOCAL_QWEN_PORT=18202; LOCAL_QWEN_BACKEND_PORT=18203; "
            "LOCAL_GEMMA_PORT=oops", fn(self.src, "_ferry_local_var"),
            "\n".join(fn(self.src, n) for n in ("_ferry_local_extra_names", "_ferry_local_extra_ports"))))
        self.assertEqual((r.returncode, r.stdout.split()), (0, ["18202", "18203"]), r.stderr)


class TestLocalModelsCommand(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = read("ferry")
        cls.tmp = tempfile.mkdtemp(prefix="ferry-local-models-cmd-")
        cls.qbin = os.path.join(cls.tmp, "qbin")
        os.makedirs(cls.qbin)
        with open(os.path.join(cls.qbin, "mlx_vlm.server"), "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(os.path.join(cls.qbin, "mlx_vlm.server"), 0o755)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def env(self, **over):
        e = {"HOME": os.path.join(self.tmp, "home"), "TMPDIR": self.tmp, "LOCAL_EXTRA_MODELS": "qwen",
             "LOCAL_QWEN_MODEL": "mlx-community/Qwen-Next-4bit", "LOCAL_QWEN_PORT": "8102",
             "LOCAL_QWEN_BACKEND_PORT": "8103", "LOCAL_QWEN_GB": "20", "LOCAL_QWEN_BIN": self.qbin,
             "LOCAL_RAM_BUDGET_GB": "60"}
        e.update(over)
        os.makedirs(e["HOME"], exist_ok=True)
        return e

    def test_yaml_from_the_built_ferry(self):
        # --yaml never probes a port, so the whole built ferry can run here.
        r = subprocess.run(["zsh", os.path.join(ROOT, "ferry"), "local-models", "--yaml"],
                           capture_output=True, text=True, timeout=120,
                           env=dict(self.env(), PATH=os.environ["PATH"]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("""  - model_name: local-qwen
    litellm_params:
      model: openai/mlx-community/Qwen-Next-4bit
      api_base: http://127.0.0.1:8102/v1
      api_key: "local"
      timeout: 1800
    model_info:
      public: true        # advertised in /v1/models
      id: local-qwen-mlx
""", r.stdout)
        self.assertIn("""  - model_name: local-inkling
    litellm_params:
      model: openai/lmstudio-community/Inkling-2-Mini-MLX-4bit
      api_base: http://127.0.0.1:8092/v1
""", r.stdout)
        try:
            import yaml
        except ImportError:
            return
        doc = yaml.safe_load("model_list:\n" + r.stdout)
        self.assertEqual([m["model_name"] for m in doc["model_list"]], ["local-inkling", "local-qwen"])

    def test_yaml_with_a_hyphenated_orch_name(self):
        r = subprocess.run(["zsh", os.path.join(ROOT, "ferry"), "local-models", "--yaml"],
                           capture_output=True, text=True, timeout=120,
                           env=dict(self.env(LOCAL_ORCH_NAME="inkling-mini"), PATH=os.environ["PATH"]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn("# local-inkling-mini is another name for the local-orch server.", r.stdout)
        self.assertIn("  - model_name: local-inkling-mini\n", r.stdout)
        self.assertIn("      id: local-inkling-mini-mlx\n", r.stdout)
        try:
            import yaml
        except ImportError:
            return
        doc = yaml.safe_load("model_list:\n" + r.stdout)
        self.assertEqual([(m["model_name"], m["model_info"]["id"]) for m in doc["model_list"]],
                         [("local-inkling-mini", "local-inkling-mini-mlx"), ("local-qwen", "local-qwen-mlx")])

    def test_yaml_refuses_a_bad_orch_name(self):
        for name in ("Inkling", "inkling-", "-x", "inkling_mini"):
            with self.subTest(name=name):
                r = subprocess.run(["zsh", os.path.join(ROOT, "ferry"), "local-models", "--yaml"],
                                   capture_output=True, text=True, timeout=120,
                                   env=dict(self.env(LOCAL_ORCH_NAME=name), PATH=os.environ["PATH"]))
                self.assertEqual(r.returncode, 1, r.stdout + r.stderr)
                self.assertIn("LOCAL_ORCH_NAME '%s' must be" % name, r.stderr)
                self.assertNotIn("model_name", r.stdout)

    def test_yaml_refuses_a_bad_config(self):
        r = subprocess.run(["zsh", os.path.join(ROOT, "ferry"), "local-models", "--yaml"],
                           capture_output=True, text=True, timeout=120,
                           env=dict(self.env(LOCAL_QWEN_GB="61"), PATH=os.environ["PATH"]))
        self.assertEqual(r.returncode, 1)
        self.assertIn("local-qwen needs 61 GB, more than the 60 GB budget", r.stderr)
        self.assertNotIn("model_name", r.stdout)

    def test_table_probes_each_supervisor_and_shows_the_budget(self):
        with tempfile.TemporaryDirectory() as d:
            log = os.path.join(d, "curl")
            script = "\n".join([
                "set -eu", "CLIENT_MODE=0", PORTS, "LOCAL_ORCH_PORT=18192",
                "LOCAL_ORCH_NAME=inkling; LOCAL_ORCH_GB=36; LOCAL_MODEL_ORCH=org/Inkling; LOCAL_GUARD_DIR=/g",
                "LOCAL_EXTRA_MODELS=qwen; LOCAL_QWEN_MODEL=org/Qwen; LOCAL_QWEN_PORT=18202",
                "LOCAL_QWEN_BACKEND_PORT=18203; LOCAL_QWEN_GB=20; LOCAL_RAM_BUDGET_GB=60",
                'curl() { print -r -- "$*" >> %s; [[ "$*" == *18192* ]] || return 7; '
                "print -r -- '{\"state\": \"ready\", \"inflight\": 2}' }" % log,
            ] + [fn(self.src, n) for n in HELPERS] + ["cmd_local_models"])
            r = zsh(script)
            with open(log) as f:
                probes = f.read().splitlines()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        rows = {l.split()[0]: l for l in r.stdout.splitlines() if l.startswith("local-")}
        self.assertEqual(sorted(rows), ["local-inkling", "local-orch", "local-qwen", "local-sub"])
        self.assertRegex(rows["local-orch"], r"org/Inkling\s+18192\s+36\s+ready, 2 in flight$")
        self.assertRegex(rows["local-qwen"], r"org/Qwen\s+18202\s+20\s+not running$")
        self.assertIn("Budget: 60 GB (LOCAL_RAM_BUDGET_GB)", r.stdout)
        self.assertIn("Memory guard: on, shared through /g", r.stdout)
        # probes only: two GETs of the status route, nothing posted
        self.assertEqual(len(probes), 2, probes)
        for p in probes:
            self.assertRegex(p, r"^-fsS -m 2 http://127\.0\.0\.1:18(192|202)/ferry/local$")

    def test_table_widens_its_lane_column_for_a_long_orch_name(self):
        def table(name):
            script = "\n".join([
                "set -eu", "CLIENT_MODE=0", PORTS, "LOCAL_ORCH_PORT=18192",
                "LOCAL_ORCH_NAME=%s; LOCAL_ORCH_GB=36; LOCAL_MODEL_ORCH=org/Inkling; LOCAL_GUARD_DIR=/g" % name,
                "LOCAL_EXTRA_MODELS=qwen; LOCAL_QWEN_MODEL=org/Qwen; LOCAL_QWEN_PORT=18202",
                "LOCAL_QWEN_BACKEND_PORT=18203; LOCAL_QWEN_GB=20; LOCAL_RAM_BUDGET_GB=60",
                "curl() { return 7 }",
            ] + [fn(self.src, n) for n in HELPERS] + ["cmd_local_models"])
            r = zsh(script)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            return [l for l in r.stdout.splitlines() if l.startswith(("LANE", "local-"))]
        short = table("inkling")
        self.assertTrue(short[0].startswith("LANE             MODEL"), short[0])  # 16 wide, as before
        long_ = table("inkling-mini")
        self.assertEqual([l.split()[0] for l in long_],
                         ["LANE", "local-orch", "local-sub", "local-inkling-mini", "local-qwen"])
        # every row's MODEL column starts at the same place, one past the longest lane
        self.assertEqual({l.index(l.split()[1]) for l in long_}, {len("local-inkling-mini") + 1})
        self.assertIn("local-inkling-mini (same server as local-orch)", "\n".join(long_))

    def test_dispatch_and_usage(self):
        self.assertRegex(read("lib/ferry-main.zsh"), r'(?m)^  local-models\)\s+cmd_local_models "\$@" ;;')
        self.assertIn("  local-models       [Host]", read("lib/ferry-usage.zsh"))
        self.assertRegex(read("build.zsh"), r"MODULES=\([^)]* local-models main\)")


if __name__ == "__main__":
    unittest.main(verbosity=2)

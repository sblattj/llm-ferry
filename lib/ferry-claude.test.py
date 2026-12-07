#!/usr/bin/env python3
"""Stdlib unittest for the HOST-side Claude Code CLI wiring.

Run:  python3 lib/ferry-claude.test.py

`ferry claude` is the Claude Code twin of `ferry opencode --wrappers`: it writes
one marker-delimited block into ~/.zshrc defining `claude-ferry()` (the cloud
pair), `claude-ferry-local()` (the GPU pair) and `claude-ferry-super()` (the
cheap cloud profile: heavy drives, super-flash on background AND subagents), so
a shell picks a lane by invoking the right function instead of exporting
ANTHROPIC_* itself. The
default action additionally records the host's endpoint in
~/.config/ferry/claude.json (host/port/lanes), snapshotting an existing one to
a .bak first; `--wrappers` installs the zshrc block and NOTHING else, because
host-reset.sh calls it once per refresh and must not churn the json.

The marker is what most of this suite is about. client-bootstrap.sh and
client-cleanup.sh both strip a block by EXACT string equality on
"# >>> ferry claude profiles >>>". A block written under any other spelling is
invisible to both, so the next bootstrap appends a SECOND definition of the
same two functions and the duplicate stays hidden until they disagree.

Runs the REAL `cmd_claude` against a throwaway $HOME — through the built
`ferry` monolith when it answers `ferry claude --help`, otherwise by sourcing
lib/ferry-core.zsh + lib/ferry-claude.zsh in a zsh subprocess.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FERRY = os.path.join(REPO, "ferry")
CLAUDE_MODULE = os.path.join(REPO, "lib", "ferry-claude.zsh")

CANON_START = "# >>> ferry claude profiles >>>"
CANON_END = "# <<< ferry claude profiles <<<"

INSTALL_HOST = "testhost"
INSTALL_PORT = "8090"

# The vars the wrappers are supposed to CREATE. The runner's own shell may
# carry ambient ANTHROPIC_* values (this host wires its own agents through
# ferry), which would fake both the behavioral assertions and the control.
ANTHROPIC_VARS = ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_MODEL",
                  "ANTHROPIC_DEFAULT_HAIKU_MODEL", "CLAUDE_CODE_DISABLE_THINKING",
                  "ANTHROPIC_CUSTOM_HEADERS")


def _monolith_supports_claude():
    """True when the built `ferry` monolith answers `ferry claude --help`.

    The monolith is GENERATED (build.zsh concatenates lib/ferry-*.zsh), so it
    lags the module until someone rebuilds. When it is stale or absent, the
    functional tests fall back to sourcing the modules directly — the contract
    under test is the module, not the packaging step.
    """
    if not os.path.exists(FERRY):
        return False
    try:
        p = subprocess.run(
            ["zsh", FERRY, "claude", "--help"],
            capture_output=True, text=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0 and "Unknown command" not in (p.stdout + p.stderr)


MONOLITH = _monolith_supports_claude()


class ClaudeHarness(unittest.TestCase):
    """Shared fixture: throwaway $HOME + TMPDIR, and the two ways to drive
    the real cmd_claude."""

    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ferry-claude-home-")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.rc = os.path.join(self.home, ".zshrc")

    # --- helpers ------------------------------------------------------------
    def env(self, path_prefix=None):
        e = os.environ.copy()
        e["HOME"] = self.home
        e["TMPDIR"] = self.home
        e["PATH"] = ((path_prefix + os.pathsep) if path_prefix else "") + e.get("PATH", "")
        for k in ANTHROPIC_VARS:
            e.pop(k, None)
        return e

    def run_install(self, *extra, host=INSTALL_HOST, port=INSTALL_PORT):
        """Drive the REAL `cmd_claude` — via the built monolith when it is in
        sync, otherwise by sourcing the lib/ modules in a zsh subprocess."""
        args = ("--host", host, "--port", port, *extra)
        if MONOLITH:
            cmd = [FERRY, "claude", *args]
        else:
            if not os.path.exists(CLAUDE_MODULE):
                self.fail(
                    "neither the built ferry monolith nor lib/ferry-claude.zsh "
                    "exists — the Claude wiring has not been built yet"
                )
            script = (
                f"source {REPO}/lib/ferry-core.zsh\n"
                f"source {REPO}/lib/ferry-claude.zsh\n"
                'cmd_claude "$@"\n'
            )
            cmd = ["zsh", "-c", script, "ferry-claude", *args]
        return subprocess.run(
            cmd, capture_output=True, text=True, env=self.env(), cwd=self.home,
        )

    def rc_text(self):
        if not os.path.exists(self.rc):
            return ""
        with open(self.rc) as f:
            return f.read()

    def count(self, needle):
        return self.rc_text().count(needle)

    def sent(self, var):
        """What each wrapper hands to claude in one variable, from a stub claude."""
        bindir = os.path.join(self.home, "sent-bin")
        os.makedirs(bindir, exist_ok=True)
        stub = os.path.join(bindir, "claude")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\nprintf "%%s" "$%s"\n' % var)
        os.chmod(stub, 0o755)
        env = self.env(path_prefix=bindir)
        env.pop("FERRY_FLEET", None)
        out = []
        for fn in ("claude-ferry", "claude-ferry-local", "claude-ferry-super"):
            r = subprocess.run(["zsh", "-c", f"source {self.rc}; {fn}"],
                               capture_output=True, text=True, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            out.append(r.stdout)
        return out

    def assert_token(self, key):
        """All three wrappers send `key`, and ~/.zshrc does not hold it (#13)."""
        self.assertEqual(self.sent("ANTHROPIC_AUTH_TOKEN"), [key] * 3)
        if key != "local":
            self.assertNotIn(key, self.rc_text())

    def canonical_block(self):
        text = self.rc_text()
        m = re.search(re.escape(CANON_START) + r"(.*?)" + re.escape(CANON_END), text, re.S)
        self.assertIsNotNone(m, "no canonical claude profiles block in ~/.zshrc")
        return m.group(1)


class WrapperInstallTest(ClaudeHarness):
    """What `ferry claude` writes into ~/.zshrc."""

    def test_fresh_install_writes_one_block_with_all_three_functions(self):
        r = self.run_install()
        self.assertEqual(r.returncode, 0, r.stderr)
        text = self.rc_text()
        self.assertEqual(text.count(CANON_START), 1)
        self.assertEqual(text.count(CANON_END), 1)
        self.assertIn("claude-ferry() {", text)
        self.assertIn("claude-ferry-local() {", text)
        self.assertIn("claude-ferry-super() {", text)
        self.assertEqual(text.count("claude-ferry() {"), 1)
        self.assertEqual(text.count("claude-ferry-local() {"), 1)
        self.assertEqual(text.count("claude-ferry-super() {"), 1)
        # The endpoint is baked into ALL THREE wrappers, and all authenticate as
        # the local ferry proxy rather than a real Anthropic account.
        self.assertEqual(text.count(f"http://{INSTALL_HOST}:{INSTALL_PORT}"), 3)
        self.assert_token("local")

    def test_is_idempotent_and_result_parses(self):
        for _ in range(3):
            self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual(self.count(CANON_START), 1)
        self.assertEqual(self.count(CANON_END), 1)
        self.assertEqual(self.count("claude-ferry-local() {"), 1)
        self.assertEqual(self.count("claude-ferry-super() {"), 1)
        r = subprocess.run(["zsh", "-n", self.rc], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"generated ~/.zshrc does not parse: {r.stderr}")

    def test_strips_a_legacy_alias_that_would_break_the_function(self):
        # An alias above a function of the same name makes zsh expand it inside
        # `name() {`, which is a parse error on every later `source ~/.zshrc`.
        with open(self.rc, "w") as f:
            f.write("alias claude-ferry='echo old'\n"
                    "alias claude-ferry-local='echo old'\n"
                    "alias claude-ferry-super='echo old'\n")
        self.assertEqual(self.run_install().returncode, 0)
        text = self.rc_text()
        self.assertNotIn("alias claude-ferry=", text)
        self.assertNotIn("alias claude-ferry-local=", text)
        self.assertNotIn("alias claude-ferry-super=", text)
        self.assertEqual(self.count(CANON_START), 1)

    def test_writes_no_bare_claude_function(self):
        # Plain `claude` belongs to whatever real installation the host has;
        # only the explicit lane-named wrappers are ferry's.
        self.assertEqual(self.run_install().returncode, 0)
        self.assertIsNone(
            re.search(r"^\s*claude\(\)", self.rc_text(), re.M),
            "bare claude() would shadow the host's own claude installation",
        )

    def test_the_thinking_kill_switch_is_local_only(self):
        """CLAUDE_CODE_DISABLE_THINKING must be set on the local wrapper only.

        The cloud lanes NEED thinking; the local GPU lanes are the ones it is
        switched off for. Both halves of that sentence are pinned here.
        """
        self.assertEqual(self.run_install().returncode, 0)
        block = self.canonical_block()
        self.assertEqual(block.count("CLAUDE_CODE_DISABLE_THINKING=1"), 1,
                         "the kill switch must appear exactly once, in local")
        local_idx = block.index("claude-ferry-local() {")
        cloud_body = block[:local_idx]
        self.assertNotIn("CLAUDE_CODE_DISABLE_THINKING", cloud_body)
        super_idx = block.index("claude-ferry-super() {")
        self.assertNotIn("CLAUDE_CODE_DISABLE_THINKING", block[super_idx:],
                         "the super profile is cloud lanes; they need thinking")

    def test_the_functions_actually_select_the_right_lanes(self):
        """Source the result and prove each wrapper exports the lane it names.

        A stub `claude` earlier on PATH echoes what it received, so this
        observes the wrapper's real effect rather than re-reading the text we
        just wrote.
        """
        self.assertEqual(self.run_install().returncode, 0)
        bindir = os.path.join(self.home, "bin")
        os.makedirs(bindir)
        stub = os.path.join(bindir, "claude")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\necho "BASE=$ANTHROPIC_BASE_URL MODEL=$ANTHROPIC_MODEL '
                    'BG=$ANTHROPIC_DEFAULT_HAIKU_MODEL '
                    'SUB=$CLAUDE_CODE_SUBAGENT_MODEL '
                    'THINK=${CLAUDE_CODE_DISABLE_THINKING:-unset}"\n')
        os.chmod(stub, 0o755)

        expectations = {
            "claude-ferry": ("http://testhost:8090", "MODEL=heavy", "BG=flash",
                             "SUB=flash", "THINK=unset"),
            "claude-ferry-local": ("http://testhost:8090", "MODEL=local-orch",
                                   "BG=local-sub", "SUB=local-sub", "THINK=1"),
            "claude-ferry-super": ("http://testhost:8090", "MODEL=heavy",
                                   "BG=super-flash", "SUB=super-flash", "THINK=unset"),
        }
        for fn, needles in expectations.items():
            r = subprocess.run(
                ["zsh", "-c", f"source {self.rc}; {fn}"],
                capture_output=True, text=True,
                env=self.env(path_prefix=bindir),
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            for needle in needles:
                self.assertIn(needle, r.stdout, f"{fn} exported the wrong lane env")

        # Control: without sourcing, the bare stub sees no ANTHROPIC_BASE_URL —
        # so the assertions above are observing the wrappers, not an ambient value.
        r = subprocess.run(
            ["zsh", "-c", "claude"], capture_output=True, text=True,
            env=self.env(path_prefix=bindir),
        )
        self.assertNotIn("BASE=http", r.stdout,
                         "ANTHROPIC_BASE_URL leaked into an unsourced shell")


class MasterKeyTest(ClaudeHarness):
    """v1.22.0 — the front door can sit behind a litellm master_key.

    client.json gains an optional `master_key` (or --key passes one); the
    wrappers then send it as ANTHROPIC_AUTH_TOKEN instead of the legacy
    'local', and the claude.json mirror records it — but ONLY when it is a
    real key: a keyless setup must keep 'local' in the wrappers and no
    master_key field in the json, exactly as before.
    """

    PROFILE_KEY = "sk-test-claude-master"

    def write_client_profile(self, master_key=None):
        fdir = os.path.join(self.home, ".config", "ferry")
        os.makedirs(fdir, exist_ok=True)
        prof = {"host": INSTALL_HOST, "port": INSTALL_PORT}
        if master_key is not None:
            prof["master_key"] = master_key
        with open(os.path.join(fdir, "client.json"), "w") as f:
            json.dump(prof, f)

    def claude_json(self):
        with open(os.path.join(self.home, ".config", "ferry", "claude.json")) as f:
            return json.load(f)

    def test_profile_master_key_is_sent_by_all_three_wrappers(self):
        self.write_client_profile(self.PROFILE_KEY)
        self.assertEqual(self.run_install().returncode, 0)
        self.assert_token(self.PROFILE_KEY)

    def test_no_key_keeps_local_and_leaves_no_master_key_in_the_mirror(self):
        self.assertEqual(self.run_install().returncode, 0)
        self.assert_token("local")
        self.assertNotIn("master_key", self.claude_json())

    def test_profile_key_is_mirrored_into_claude_json(self):
        self.write_client_profile(self.PROFILE_KEY)
        self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual(self.claude_json()["master_key"], self.PROFILE_KEY)

    def test_the_key_flag_overrides_the_profile(self):
        self.write_client_profile(self.PROFILE_KEY)
        self.assertEqual(self.run_install("--key", "sk-flag-key").returncode, 0)
        self.assert_token("sk-flag-key")
        self.assertNotIn(self.PROFILE_KEY, self.rc_text())
        self.assertEqual(self.claude_json()["master_key"], "sk-flag-key")

    def test_a_literal_local_flag_counts_as_keyless(self):
        # --key local is the keyless default spelled out; the mirror must not
        # record it as if it were a real credential.
        self.assertEqual(self.run_install("--key", "local").returncode, 0)
        self.assert_token("local")
        self.assertNotIn("master_key", self.claude_json())

    def test_re_running_without_a_key_clears_a_stale_key(self):
        # A key removed from client.json is gone from the wrappers instead of
        # surviving as a stale credential.
        self.write_client_profile(self.PROFILE_KEY)
        self.assertEqual(self.run_install().returncode, 0)
        self.write_client_profile()
        self.assertEqual(self.run_install().returncode, 0)
        text = self.rc_text()
        self.assertNotIn(self.PROFILE_KEY, text)
        self.assert_token("local")

    def test_the_wrapper_actually_exports_the_key(self):
        """Behavioral: source the block and run a stub claude that echoes the
        token it received, so the assertion observes the wrapper's real
        effect rather than re-reading the text we just wrote."""
        self.write_client_profile(self.PROFILE_KEY)
        self.assertEqual(self.run_install().returncode, 0)
        bindir = os.path.join(self.home, "bin")
        os.makedirs(bindir)
        stub = os.path.join(bindir, "claude")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\necho "TOKEN=$ANTHROPIC_AUTH_TOKEN"\n')
        os.chmod(stub, 0o755)
        r = subprocess.run(
            ["zsh", "-c", "source %s; claude-ferry-super" % self.rc],
            capture_output=True, text=True, env=self.env(path_prefix=bindir),
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"TOKEN={self.PROFILE_KEY}", r.stdout)

    DEVICE_KEY = "fk-mbp-" + "c" * 32

    def test_the_wrappers_drop_an_inherited_anthropic_api_key(self):
        """Claude Code sends BOTH `Authorization: Bearer <AUTH_TOKEN>` and
        `x-api-key: <ANTHROPIC_API_KEY>` when both are set, and the front door
        refuses a device key beside a different credential as ambiguous. So
        every wrapper must hand claude an env WITHOUT ANTHROPIC_API_KEY, while
        still exporting the rest of what it sets."""
        fdir = os.path.join(self.home, ".config", "ferry")
        os.makedirs(fdir, exist_ok=True)
        with open(os.path.join(fdir, "client.json"), "w") as f:
            json.dump({"host": INSTALL_HOST, "port": INSTALL_PORT,
                       "api_key": self.DEVICE_KEY, "key_name": "mbp"}, f)
        self.assertEqual(self.run_install().returncode, 0)
        bindir = os.path.join(self.home, "bin")
        os.makedirs(bindir)
        stub = os.path.join(bindir, "claude")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\necho "API=${ANTHROPIC_API_KEY:-unset} '
                    'TOKEN=$ANTHROPIC_AUTH_TOKEN BASE=$ANTHROPIC_BASE_URL '
                    'MODEL=$ANTHROPIC_MODEL ARGS=$*"\n')
        os.chmod(stub, 0o755)
        env = self.env(path_prefix=bindir)
        env["ANTHROPIC_API_KEY"] = "sk-ant-shell-exported"
        for fn, model in (("claude-ferry", "heavy"), ("claude-ferry-local", "local-orch"),
                          ("claude-ferry-super", "heavy")):
            with self.subTest(wrapper=fn):
                r = subprocess.run(["zsh", "-c", f"source {self.rc}; {fn} -p hi"],
                                   capture_output=True, text=True, env=env)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn("API=unset", r.stdout)
                self.assertIn(f"TOKEN={self.DEVICE_KEY}", r.stdout)
                self.assertIn("BASE=http://testhost:8090", r.stdout)
                self.assertIn(f"MODEL={model}", r.stdout)
                self.assertIn("ARGS=-p hi", r.stdout)
        # Control: the unwrapped stub does see the exported key, so API=unset
        # above is the wrappers' doing, not an absent variable.
        r = subprocess.run(["zsh", "-c", "claude"], capture_output=True, text=True, env=env)
        self.assertIn("API=sk-ant-shell-exported", r.stdout)

    def test_a_device_key_is_sent_and_mirrored_as_api_key(self):
        fdir = os.path.join(self.home, ".config", "ferry")
        os.makedirs(fdir, exist_ok=True)
        with open(os.path.join(fdir, "client.json"), "w") as f:
            json.dump({"host": INSTALL_HOST, "port": INSTALL_PORT,
                       "api_key": self.DEVICE_KEY, "key_name": "mbp"}, f)
        self.assertEqual(self.run_install().returncode, 0)
        self.assert_token(self.DEVICE_KEY)
        mirror = self.claude_json()
        self.assertEqual(mirror["api_key"], self.DEVICE_KEY)
        self.assertNotIn("master_key", mirror)


class ClaudeJsonTest(ClaudeHarness):
    """The default action records the endpoint; --wrappers must not touch it."""

    def json_path(self, name="claude.json"):
        return os.path.join(self.home, ".config", "ferry", name)

    def read_json(self, path):
        with open(path) as f:
            return json.load(f)

    def test_default_writes_claude_json_with_host_port_lanes(self):
        self.assertEqual(self.run_install().returncode, 0)
        cfg = self.read_json(self.json_path())
        self.assertEqual(cfg["host"], INSTALL_HOST)
        self.assertEqual(cfg["port"], INSTALL_PORT)
        self.assertTrue(cfg.get("lanes"), "claude.json must record the lane table")

    def test_second_run_snapshots_the_previous_config(self):
        self.assertEqual(self.run_install(host="onehost", port="8090").returncode, 0)
        self.assertEqual(self.run_install(host="twohost", port="8090").returncode, 0)

        # Both .bak spellings the installer could plausibly use: a plain
        # claude.json.bak, or claude.json.<UTC>.bak (timestamp first).
        snaps = sorted(glob.glob(self.json_path() + ".bak*")
                       + glob.glob(self.json_path() + "*.bak"))
        self.assertTrue(snaps, "the pre-existing claude.json was not snapshotted")
        with open(snaps[0]) as f:
            self.assertEqual(json.load(f).get("host"), "onehost",
                             "the .bak does not hold the PREVIOUS config")
        self.assertEqual(self.read_json(self.json_path())["host"], "twohost",
                         "the live config does not hold the latest host")

    def test_a_device_key_replacing_the_master_redacts_it_in_every_backup(self):
        master, device = "sk-bak-master", "fk-mbp-" + "e" * 32
        self.assertEqual(self.run_install("--key", master).returncode, 0)
        self.assertEqual(self.run_install("--key", master).returncode, 0)
        r = self.run_install("--key", device)
        self.assertEqual(r.returncode, 0, r.stderr)
        baks = sorted(glob.glob(self.json_path() + ".*.bak"))
        self.assertEqual(len(baks), 2)
        for bak in baks:
            with open(bak) as f:
                text = f.read()
            self.assertNotIn(master, text)
            self.assertIn("<redacted: replaced by ferry device key>", text)
        self.assertEqual(self.read_json(self.json_path())["api_key"], device)
        self.assertNotIn(master, r.stdout + r.stderr)

    def test_a_master_rewrite_keeps_the_backup_verbatim(self):
        # Control: no device key replaces it, so nothing is redacted.
        self.assertEqual(self.run_install("--key", "sk-bak-master").returncode, 0)
        self.assertEqual(self.run_install("--key", "sk-bak-master").returncode, 0)
        (bak,) = glob.glob(self.json_path() + ".*.bak")
        with open(bak) as f:
            self.assertIn("sk-bak-master", f.read())

    def test_wrappers_flag_installs_but_leaves_claude_json_alone(self):
        self.assertEqual(self.run_install().returncode, 0)
        path = self.json_path()
        with open(path, "rb") as f:
            before = f.read()
        before_mtime = os.stat(path).st_mtime_ns

        self.assertEqual(self.run_install("--wrappers").returncode, 0)

        with open(path, "rb") as f:
            self.assertEqual(f.read(), before, "--wrappers rewrote claude.json")
        self.assertEqual(os.stat(path).st_mtime_ns, before_mtime,
                         "--wrappers rewrote (at least re-touched) claude.json")
        # ...and the flag did do its own job, so this test cannot pass vacuously.
        self.assertIn(CANON_START, self.rc_text())


class ScriptContractTest(unittest.TestCase):
    """Cheap static checks pinning the cross-seat wiring contracts."""

    def read(self, rel):
        with open(os.path.join(REPO, rel)) as f:
            return f.read()

    def test_client_bootstrap_gains_the_no_claude_scope(self):
        text = self.read("client-bootstrap.sh")
        self.assertIn("--no-claude", text,
                      "client-bootstrap.sh has no --no-claude scope")
        self.assertIn("claude_mode", text,
                      "client-bootstrap.sh does not record claude_mode in client.json")
        self.assertRegex(text, r"ferry[\"']? claude\b",
                         'client-bootstrap.sh never invokes the CLI\'s "claude" subcommand')

    def test_client_reset_honours_the_recorded_claude_mode(self):
        self.assertIn("claude_mode", self.read("client-reset.sh"))

    def test_client_cleanup_strips_the_claude_marker_block(self):
        self.assertIn(CANON_START, self.read("client-cleanup.sh"))

    def test_install_module_defines_the_claude_wrapper_installer(self):
        self.assertIn("_ferry_install_claude_wrappers", self.read("lib/ferry-install.zsh"))

    def test_host_reset_refreshes_the_claude_wrappers(self):
        self.assertIn("claude --wrappers", self.read("host-reset.sh"))

    # --- the super-lane wiring contract (sibling seats) ----------------------
    # These pin work that lands in OTHER files: client-bootstrap.sh and
    # client-reset.sh route an opencode-super profile, and host-reset.sh writes
    # the host's opencode-super.json. A failure here before the sibling seats
    # land is the contract being enforced loudly, not a bug in this module.

    def test_client_bootstrap_wires_the_super_profile(self):
        self.assertIn("opencode-super", self.read("client-bootstrap.sh"))

    def test_client_reset_reapplies_the_super_profile(self):
        self.assertIn("opencode-super", self.read("client-reset.sh"))

    def test_host_reset_writes_the_super_profile(self):
        self.assertIn("opencode-super", self.read("host-reset.sh"))

    def test_build_orders_claude_before_main(self):
        text = self.read("build.zsh")
        m = re.search(r"MODULES=\(([^)]*)\)", text)
        self.assertIsNotNone(m, "build.zsh MODULES array not found")
        mods = m.group(1).split()
        # build.zsh cats lib/ferry-$m.zsh, so the array holds STEMS ('claude'),
        # not filenames — accept either spelling; the contract is the ORDER.
        claude = next((i for i, n in enumerate(mods)
                       if n in ("claude", "ferry-claude.zsh")), None)
        main = next((i for i, n in enumerate(mods)
                     if n in ("main", "ferry-main.zsh")), None)
        self.assertIsNotNone(claude,
                             "build.zsh MODULES is missing the claude module")
        self.assertIsNotNone(main, "build.zsh MODULES is missing ferry-main.zsh")
        self.assertLess(
            claude, main,
            "the claude module must assemble before ferry-main.zsh (dispatch last)",
        )


class CustomHeadersTest(ClaudeHarness):
    """v1.26.0 - the wrappers carry X-Ferry-Client / X-Ferry-Fleet so the front
    door's fleet resolver (front/ferry_front.py) can identify the caller and
    honour a one-shot FERRY_FLEET override, per
    docs/superpowers/specs/2026-09-04-fleets-design.md §6.
    """

    def write_client_profile_named(self, name):
        fdir = os.path.join(self.home, ".config", "ferry")
        os.makedirs(fdir, exist_ok=True)
        with open(os.path.join(fdir, "client.json"), "w") as f:
            json.dump({"host": INSTALL_HOST, "port": INSTALL_PORT, "name": name}, f)

    def test_a_host_install_sends_the_host_identity(self):
        # No client.json in this throwaway $HOME, so the name is "host".
        self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual(self.sent("ANTHROPIC_CUSTOM_HEADERS"), ["X-Ferry-Client: host"] * 3)

    def test_a_named_client_profile_sends_the_client_name(self):
        self.write_client_profile_named("laptop")
        self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual(self.sent("ANTHROPIC_CUSTOM_HEADERS"), ["X-Ferry-Client: laptop"] * 3)

    def test_the_fleet_conditional_survives_install_time_substitution_unexpanded(self):
        # The template is a QUOTED heredoc (<<'EOF' in
        # _ferry_install_claude_wrappers), so ${FERRY_FLEET:+...} must reach
        # ~/.zshrc byte-for-byte and only expand when the wrapper FUNCTION runs.
        self.assertEqual(self.run_install().returncode, 0)
        self.assertIn("${FERRY_FLEET:+", self.rc_text())

    def test_the_installed_block_parses_on_its_own(self):
        self.assertEqual(self.run_install().returncode, 0)
        block = self.canonical_block()
        frag = os.path.join(self.home, "block-fragment.zsh")
        with open(frag, "w") as f:
            f.write(block)
        r = subprocess.run(["zsh", "-n", frag], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"the installed block does not parse: {r.stderr}")

    def test_fleet_header_only_appears_when_ferry_fleet_is_set(self):
        self.assertEqual(self.run_install().returncode, 0)
        bindir = os.path.join(self.home, "bin")
        os.makedirs(bindir)
        # The wrappers invoke `command claude "$@"`, which bypasses a shell
        # FUNCTION of the same name - so the fake claude must be a real
        # executable on PATH, not a function (same pattern as
        # test_the_functions_actually_select_the_right_lanes above).
        stub = os.path.join(bindir, "claude")
        with open(stub, "w") as f:
            f.write('#!/bin/sh\necho "HEADERS=$ANTHROPIC_CUSTOM_HEADERS"\n')
        os.chmod(stub, 0o755)

        probe = os.path.join(self.home, "probe.zsh")
        with open(probe, "w") as f:
            f.write(f"source {self.rc}\nclaude-ferry\n")

        env_with_fleet = self.env(path_prefix=bindir)
        # An ambient ANTHROPIC_CUSTOM_HEADERS would fake this test's own
        # control (see the ANTHROPIC_VARS step above) - scrub it explicitly
        # here too, belt and suspenders with the harness-wide scrub.
        env_with_fleet.pop("ANTHROPIC_CUSTOM_HEADERS", None)
        env_with_fleet["FERRY_FLEET"] = "international"
        r_with = subprocess.run(["zsh", probe], capture_output=True, text=True,
                                env=env_with_fleet)

        env_without_fleet = self.env(path_prefix=bindir)
        env_without_fleet.pop("ANTHROPIC_CUSTOM_HEADERS", None)
        env_without_fleet.pop("FERRY_FLEET", None)
        r_without = subprocess.run(["zsh", probe], capture_output=True, text=True,
                                   env=env_without_fleet)

        self.assertEqual(r_with.returncode, 0, r_with.stderr)
        self.assertEqual(r_without.returncode, 0, r_without.stderr)
        self.assertNotEqual(r_with.stdout, r_without.stdout)
        # The real newline between the two headers, not just the fleet
        # header's own text - a construct that emits the five literal bytes
        # `$'\n'` instead of a newline would still contain the substring
        # "X-Ferry-Fleet: international" and pass a weaker assertion.
        self.assertIn("X-Ferry-Client: host\nX-Ferry-Fleet: international", r_with.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""Stdlib unittest: the claude-ferry and codex-ferry wrappers look up the client
name and the ferry key when they run; ~/.zshrc holds neither (#13).

Run:  python3 lib/ferry-wrapperid.test.py

Runs the REAL `ferry` against a throwaway $HOME, then sources the ~/.zshrc it
wrote with stub `claude`, `codex` and `hostname` commands on PATH.
"""
import glob
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FERRY = os.path.join(REPO, "ferry")
AT = ["--host", "ferry.example", "--port", "8090"]
TOOLS = {"claude": ("claude-ferry", "claude-ferry-local", "claude-ferry-super"),
         "codex": ("codex-ferry", "codex-ferry-flash")}
KEY, KEY2 = "fk-made-up-device-1", "fk-made-up-device-2"

# What v1.56.3 wrote, cut down to the lines that carry the two values.
OLD_BLOCKS = """# >>> ferry claude profiles >>>
claude-ferry() {
  local nl=$'\\n'
  env -u ANTHROPIC_API_KEY ANTHROPIC_BASE_URL="http://ferry.example:8090" \\
      ANTHROPIC_AUTH_TOKEN=%(key)s \\
      ANTHROPIC_CUSTOM_HEADERS="X-Ferry-Client: old-laptop${FERRY_FLEET:+${nl}X-Ferry-Fleet: $FERRY_FLEET}" \\
      command claude "$@"
}
# <<< ferry claude profiles <<<
export BETWEEN=1
# >>> ferry codex profiles >>>
_codex_ferry_run() {
  local model="$1"; shift
  local hdrs='{"X-Ferry-Client"="old-laptop"'
  hdrs+='}'
  FERRY_CODEX_KEY='%(key)s' codex \\
      -c "model_providers.ferry.http_headers=${hdrs}" \\
      "$@"
}
codex-ferry() { _codex_ferry_run heavy "$@"; }
# <<< ferry codex profiles <<<
"""


class Case(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ferry-wrapperid-")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.rc = os.path.join(self.home, ".zshrc")
        self.conf = os.path.join(self.home, ".config", "ferry")
        self.bin = os.path.join(self.home, "stub-bin")
        self.work = os.path.join(self.home, "work")
        for d in (self.conf, self.bin, self.work):
            os.makedirs(d)
        # Each stub dumps the one thing the wrapper gave it, NUL-separated.
        self.stub("claude", 'printf "%s\\0" "$ANTHROPIC_AUTH_TOKEN" "$ANTHROPIC_CUSTOM_HEADERS" "$@"')
        self.stub("codex", 'printf "%s\\0" "$FERRY_CODEX_KEY" "$@"')
        self.stub("hostname", 'echo "${FAKE_HOSTNAME:-Stub-Mac}"')

    def stub(self, name, body):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(p, 0o755)

    def env(self, **extra):
        e = {k: v for k, v in os.environ.items()
             if not k.startswith(("ANTHROPIC_", "FERRY_", "CLAUDE_CODE_", "LITELLM_"))
             and k != "CODEX_HOME"}
        e.update(HOME=self.home, TMPDIR=self.home,
                 PATH=self.bin + os.pathsep + e["PATH"], **extra)
        return e

    def client(self, **fields):
        with open(os.path.join(self.conf, "client.json"), "w") as f:
            json.dump({"host": "ferry.example", "port": 8090, **fields}, f)

    def install(self, *extra, tools=TOOLS):
        out = ""
        for t in tools:
            p = subprocess.run([FERRY, t, *AT, *extra], env=self.env(), cwd=self.home,
                               stdin=subprocess.DEVNULL, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out += p.stdout + p.stderr
        return out

    def rc_text(self):
        with open(self.rc) as f:
            return f.read()

    def call(self, fn, **env):
        return subprocess.run(["zsh", "-f", "-c", f"source {self.rc}; {fn} hi"],
                              env=self.env(**env), cwd=self.work, capture_output=True,
                              stdin=subprocess.DEVNULL, text=True)

    def sent(self, fn, **env):
        """(client name, key) as the real program would get them."""
        p = self.call(fn, **env)
        self.assertEqual(p.returncode, 0, f"{fn}: {p.stderr}")
        self.assertEqual(p.stderr, "", fn)
        parts = p.stdout.split("\0")[:-1]
        self.assertEqual(parts[-1], "hi", fn)
        if fn.startswith("claude"):
            return parts[1].removeprefix("X-Ferry-Client: "), parts[0]
        hdr = next(a for a in parts if a.startswith("model_providers.ferry.http_headers="))
        return hdr.split('"X-Ferry-Client"="')[1].split('"')[0], parts[0]

    def each(self):
        for tool, fns in TOOLS.items():
            for fn in fns:
                with self.subTest(wrapper=fn):
                    yield tool, fn


class LookupTest(Case):
    def test_the_block_holds_neither_the_name_nor_the_key(self):
        self.client(name="laptop-a", api_key=KEY)
        self.install()
        self.assertNotIn("laptop-a", self.rc_text())
        self.assertNotIn(KEY, self.rc_text())
        for _, fn in self.each():
            self.assertEqual(self.sent(fn), ("laptop-a", KEY))

    def test_one_block_under_two_machine_names_sends_two_names(self):
        self.client(api_key=KEY)
        self.install()
        for _, fn in self.each():
            self.assertEqual(self.sent(fn, FAKE_HOSTNAME="Laptop-A")[0], "laptop-a")
            self.assertEqual(self.sent(fn, FAKE_HOSTNAME="Laptop-B")[0], "laptop-b")

    def test_one_block_on_two_clients_sends_each_ones_name_and_key(self):
        self.client(name="laptop-a", api_key=KEY)
        self.install()
        before = self.rc_text()
        self.client(name="laptop-b", api_key=KEY2)
        for _, fn in self.each():
            self.assertEqual(self.sent(fn), ("laptop-b", KEY2))
        self.assertEqual(self.rc_text(), before)

    def test_a_device_key_wins_over_the_master_key(self):
        self.client(name="a", master_key="sk-made-up")
        self.install()
        for _, fn in self.each():
            self.assertEqual(self.sent(fn)[1], "sk-made-up")
        self.client(name="a", master_key="sk-made-up", api_key=KEY)
        for _, fn in self.each():
            self.assertEqual(self.sent(fn)[1], KEY)

    def test_awkward_keys_survive(self):
        for key in ("it's", 'say "hi"', "$HOME and `id` $(id)", " two  spaces ", "back\\slash\\n", "*"):
            for how in ("client.json", "--key"):
                self.client(name="a", **({"master_key": key} if how == "client.json" else {}))
                self.install(*(["--key", key] if how == "--key" else []))
                for _, fn in self.each():
                    with self.subTest(key=key, how=how):
                        self.assertEqual(self.sent(fn), ("a", key))

    def test_the_wrappers_survive_odd_shell_options(self):
        self.client(name="laptop-a", api_key=KEY)
        self.install()
        for opts in ("ksh_arrays sh_word_split", "no_unset", "extended_glob glob_subst"):
            for _, fn in self.each():
                with self.subTest(opts=opts):
                    p = subprocess.run(
                        ["zsh", "-f", "-c", f"source {self.rc}; setopt {opts}; {fn} hi"],
                        env=self.env(), cwd=self.work, capture_output=True, text=True)
                    self.assertEqual((p.returncode, p.stderr), (0, ""))
                    self.assertEqual(p.stdout.split("\0")[0], KEY)


class NoKeyTest(Case):
    def test_the_host_keeps_sending_host_and_local(self):
        """No client.json. The front door knows its own machine by that name."""
        self.install()
        for _, fn in self.each():
            self.assertEqual(self.sent(fn), ("host", "local"))

    def test_a_client_without_a_key_sends_local(self):
        self.client(name="laptop-a")
        self.install()
        for _, fn in self.each():
            self.assertEqual(self.sent(fn), ("laptop-a", "local"))


class BrokenConfigTest(Case):
    def refuses(self, path):
        for _, fn in self.each():
            p = self.call(fn)
            self.assertNotEqual(p.returncode, 0)
            self.assertEqual(p.stdout, "", "the real program was started anyway")
            self.assertIn(os.path.basename(path), p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertNotIn(KEY, p.stderr)

    def test_a_broken_client_json_is_an_error_not_another_key(self):
        path = os.path.join(self.conf, "client.json")
        for body in ("", '{"api_key": "%s"' % KEY, "[]", '{"api_key": ["%s"]}' % KEY,
                     '{"name": 5}'):
            self.client(name="a", api_key=KEY)
            self.install()
            with open(path, "w") as f:
                f.write(body)
            with self.subTest(body=body):
                self.refuses(path)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_an_unreadable_client_json_is_an_error(self):
        self.client(name="a", api_key=KEY)
        self.install()
        path = os.path.join(self.conf, "client.json")
        os.chmod(path, 0)
        self.refuses(path)

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_an_unreadable_or_empty_key_file_is_an_error(self):
        self.client(name="a", api_key=KEY)
        self.install("--key", KEY2)
        files = [os.path.join(self.conf, t + ".key") for t in TOOLS]
        for path in files:
            os.chmod(path, 0)
        self.refuses(".key")
        for path in files:
            os.chmod(path, 0o600)
            open(path, "w").close()
        self.refuses(".key")


class KeyFlagTest(Case):
    def key_files(self):
        return sorted(os.path.basename(p) for p in glob.glob(self.conf + "/*.key"))

    def test_a_key_given_by_hand_is_kept_private_and_used(self):
        for wrappers in ([], ["--wrappers"]):
            for client in (True, False):
                with self.subTest(wrappers=wrappers, client=client):
                    if client:
                        self.client(name="a", api_key=KEY)
                    elif os.path.exists(self.conf + "/client.json"):
                        os.unlink(self.conf + "/client.json")
                    out = self.install("--key", KEY2, *wrappers)
                    self.assertNotIn(KEY2, out + self.rc_text())
                    self.assertEqual(self.key_files(), ["claude.key", "codex.key"])
                    for n in self.key_files():
                        mode = os.stat(os.path.join(self.conf, n)).st_mode
                        self.assertEqual(stat.S_IMODE(mode), 0o600)
                    for _, fn in self.each():
                        self.assertEqual(self.sent(fn)[1], KEY2)

    def test_a_run_without_the_flag_goes_back_to_client_json(self):
        self.client(name="a", api_key=KEY)
        self.install("--key", KEY2)
        self.install()
        self.assertEqual(self.key_files(), [])
        for _, fn in self.each():
            self.assertEqual(self.sent(fn)[1], KEY)

    def test_the_flag_with_client_jsons_own_key_still_follows_client_json(self):
        """client-reset.sh passes the stored key as --key on every update."""
        self.client(name="a", api_key=KEY)
        self.install("--key", KEY)
        self.assertEqual(self.key_files(), [])
        self.client(name="a", api_key=KEY2)
        for _, fn in self.each():
            self.assertEqual(self.sent(fn)[1], KEY2)


class OldBlockTest(Case):
    def test_a_rerun_replaces_a_block_with_fixed_values(self):
        with open(self.rc, "w") as f:
            f.write("export TOP=1\n" + OLD_BLOCKS % {"key": KEY} + "export KEEP=1\n")
        self.client(name="laptop-a", api_key=KEY2)
        self.assertEqual(self.sent("claude-ferry"), ("old-laptop", KEY))  # control
        self.install()
        text = self.rc_text()
        for gone in ("old-laptop", KEY, KEY2, "laptop-a"):
            self.assertNotIn(gone, text)
        for kept in ("export TOP=1\n", "export BETWEEN=1\n", "export KEEP=1\n"):
            self.assertEqual(text.count(kept), 1)
        for tool in TOOLS:
            self.assertEqual(text.count(f"# >>> ferry {tool} profiles >>>"), 1)
        for _, fn in self.each():
            self.assertEqual(self.sent(fn), ("laptop-a", KEY2))

    def test_an_old_master_key_is_blanked_in_the_backups_by_a_device_key(self):
        master = "sk-made-up-master"
        with open(self.rc, "w") as f:
            f.write(OLD_BLOCKS % {"key": master})
        self.client(name="a", api_key=KEY)
        self.install()
        backups = glob.glob(self.rc + ".ferry.*.bak")
        self.assertTrue(backups)
        for p in [self.rc] + backups:
            with open(p) as f:
                self.assertNotIn(master, f.read(), p)

    def test_a_backup_of_a_new_block_is_an_exact_copy(self):
        """The lookup line looks like a key setting; it must not be blanked."""
        self.client(name="a", api_key=KEY)
        self.install()
        before = self.rc_text()
        for t in TOOLS:
            p = subprocess.run([FERRY, t, "--host", "other.example", "--port", "8090"],
                               env=self.env(), cwd=self.home, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
        first = sorted(glob.glob(self.rc + ".ferry.*.bak"))[-2]
        with open(first) as f:
            self.assertEqual(f.read(), before)


class LeakTest(Case):
    def test_the_key_is_in_no_arguments_but_envs_own(self):
        """`env` already carried the claude key in v1.56.3; nothing else may."""
        self.client(name="a", api_key=KEY)
        self.install()
        log = os.path.join(self.home, "argv.log")
        for name in ("python3", "hostname", "tr", "cat"):
            real = shutil.which(name)
            self.stub(name, f'printf "%s\\n" "{name} $*" >> "{log}"\nexec "{real}" "$@"')
        for _, fn in self.each():
            self.assertEqual(self.sent(fn), ("a", KEY))
        with open(log) as f:
            seen = f.read()
        self.assertIn("python3 ", seen)  # control: the log does record the lookup
        self.assertNotIn(KEY, seen)
        p = self.call("codex-ferry")
        self.assertFalse([a for a in p.stdout.split("\0")[1:] if KEY in a])

    def test_the_lookup_leaves_nothing_in_the_shell(self):
        self.client(name="a", api_key=KEY)
        self.install()
        for _, fn in self.each():
            p = subprocess.run(["zsh", "-f", "-c", f"source {self.rc}; {fn} >/dev/null; set; env"],
                               env=self.env(), cwd=self.work, capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertNotIn(KEY, p.stdout)

    def test_a_json_py_in_the_project_is_not_run(self):
        """The wrappers start in whatever project the user is in."""
        self.client(name="a", api_key=KEY)
        self.install()
        with open(os.path.join(self.work, "json.py"), "w") as f:
            f.write("raise SystemExit('planted json.py ran')\n")
        for _, fn in self.each():
            self.assertEqual(self.sent(fn), ("a", KEY))


if __name__ == "__main__":
    unittest.main(verbosity=2)

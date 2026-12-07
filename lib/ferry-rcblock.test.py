#!/usr/bin/env python3
"""Stdlib unittest for every place that rewrites a marked block in ~/.zshrc (#11).

Run:  python3 lib/ferry-rcblock.test.py

Each writer used to drop every line after its start marker until it met the end
marker. With the end marker gone (a hand edit, a bad merge) that was the rest of
the file, with no backup. These tests run the REAL `ferry`, client-bootstrap.sh
and client-cleanup.sh against a throwaway $HOME.
"""
import glob
import importlib.util
import os
import re
import stat
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "clientbootstrap", os.path.join(REPO, "lib", "ferry-clientbootstrap.test.py"))
cb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cb)

FERRY = os.path.join(REPO, "ferry")
LOCAL = ["--host", "127.0.0.1", "--port", "8090"]
QUIET = ["--no-claude", "--no-cline", "--no-codex", "--no-prime"]
BOOT = ["zsh", cb.BOOTSTRAP] + QUIET
CLEAN = ["zsh", cb.CLEANUP]


def marks(name):
    return f"# >>> ferry {name} >>>", f"# <<< ferry {name} <<<"


# label -> (command, block name)
INSTALLERS = {
    "ferry env --write": ([FERRY, "env", "--host", "127.0.0.1", "--write"], "env"),
    "ferry opencode --wrappers": ([FERRY, "opencode", "--wrappers"], "opencode profiles"),
    "ferry claude --wrappers": ([FERRY, "claude", "--wrappers"] + LOCAL, "claude profiles"),
    "ferry codex --wrappers": ([FERRY, "codex", "--wrappers"] + LOCAL, "codex profiles"),
    "client-bootstrap.sh": (BOOT, "opencode profiles"),
    "client-bootstrap.sh --profiles-only": (BOOT + ["--profiles-only"], "opencode profiles"),
}
REMOVERS = {
    f"client-cleanup.sh ({n})": (CLEAN, n)
    for n in ("opencode profiles", "claude profiles", "codex profiles")
}
WRITERS = {**INSTALLERS, **REMOVERS}

TOP = "export TOP=1\n"
# .local/bin is mentioned so the bootstrap has no PATH line of its own to add.
USER = 'export PATH="$HOME/.local/bin:$PATH"\nalias ll=\'ls -la\'\nexport KEEP=1\n'


class RcCase(cb.ClientHarness):
    def setUp(self):
        super().setUp()
        self.rc = self.path(".zshrc")

    def write(self, text, path=None):
        with open(path or self.rc, "w", newline="") as f:
            f.write(text)

    def text(self, path=None):
        with open(path or self.rc, newline="") as f:
            return f.read()

    def run_writer(self, cmd):
        return subprocess.run(cmd, env=self.env(), cwd=self.home, text=True,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=180)

    def backups(self):
        return sorted(glob.glob(self.rc + ".ferry.*.bak"))


class DamagedBlockTest(RcCase):
    def test_missing_end_marker_keeps_the_user_lines(self):
        """The acceptance case of #11, for every writer."""
        for label, (cmd, name) in WRITERS.items():
            with self.subTest(writer=label):
                start, _ = marks(name)
                self.write(TOP + start + "\nexport OLD=1\n" + USER)
                self.run_writer(cmd)
                self.assertIn("export KEEP=1", self.text(), f"{label} deleted user lines")

    def test_every_kind_of_damage_leaves_the_file_alone(self):
        for label, (cmd, name) in WRITERS.items():
            s, e = marks(name)
            shapes = {
                "missing end": [s, "export OLD=1"],
                "missing start": ["export OLD=1", e],
                "start twice": [s, "export OLD=1", s, e],
                "end twice": [s, "export OLD=1", e, "export MID=1", e],
                "block twice": [s, e, "export MID=1", s, e],
                "out of order": [e, "export OLD=1", s],
                "another block inside": [s, marks("other")[0], "export MID=1", e],
            }
            for shape, lines in shapes.items():
                with self.subTest(writer=label, shape=shape):
                    before = TOP + "\n".join(lines) + "\n" + USER + "\n\n"
                    self.write(before)
                    p = self.run_writer(cmd)
                    out = p.stdout + p.stderr
                    self.assertEqual(self.text(), before)
                    self.assertNotEqual(p.returncode, 0, out)
                    self.assertIn(f"ferry {name}", out)
                    self.assertIn("To fix", out)
                    self.assertEqual(self.backups(), [])


class HealthyBlockTest(RcCase):
    def test_updates_in_place_keeps_a_backup_and_a_second_run_changes_nothing(self):
        for label, (cmd, name) in INSTALLERS.items():
            with self.subTest(writer=label):
                for b in self.backups():
                    os.unlink(b)
                s, e = marks(name)
                before = (TOP + "alias host-code='old'\n" + f"{s}\nexport OLD=1\n{e}\n" + USER)
                self.write(before)
                os.chmod(self.rc, 0o640)
                p = self.run_writer(cmd)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                after = self.text()
                self.assertTrue(after.startswith(TOP), after)
                self.assertTrue(after.endswith(e + "\n" + USER), "the block moved")
                self.assertNotIn("export OLD=1", after)
                self.assertEqual((after.count(s), after.count(e)), (1, 1))
                self.assertEqual(stat.S_IMODE(os.stat(self.rc).st_mode), 0o640)
                saved = self.backups()
                self.assertIn(before, [self.text(b) for b in saved])
                for b in saved:
                    self.assertEqual(stat.S_IMODE(os.stat(b).st_mode), 0o600)

                st = os.stat(self.rc)
                p = self.run_writer(cmd)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertEqual(self.text(), after)
                self.assertEqual((os.stat(self.rc).st_ino, os.stat(self.rc).st_mtime_ns),
                                 (st.st_ino, st.st_mtime_ns), "the second run wrote the file")
                self.assertEqual(self.backups(), saved)

    def test_a_symlinked_rc_stays_a_symlink(self):
        os.makedirs(self.path("dotfiles"))
        real = self.path("dotfiles", "zshrc")
        for label, (cmd, name) in WRITERS.items():
            with self.subTest(writer=label):
                if os.path.lexists(self.rc):
                    os.unlink(self.rc)
                s, e = marks(name)
                self.write(TOP + "alias host-code='old'\n" + f"{s}\nexport OLD=1\n{e}\n" + USER,
                           real)
                os.symlink(os.path.join("dotfiles", "zshrc"), self.rc)
                p = self.run_writer(cmd)
                self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
                self.assertTrue(os.path.islink(self.rc), "the symlink was replaced by a file")
                self.assertNotIn("export OLD=1", self.text(real))
                self.assertIn("export KEEP=1", self.text(real))
                # A backup can hold a key: never next to the target, which is
                # often a git repo of dotfiles.
                self.assertEqual(os.listdir(self.path("dotfiles")), ["zshrc"])

    def test_cleanup_removes_healthy_blocks_and_keeps_a_backup(self):
        blocks = "".join("{}\nexport OLD=1\n{}\n".format(*marks(n))
                         for n in ("opencode profiles", "claude profiles", "codex profiles"))
        before = TOP + blocks + USER
        self.write(before)
        p = self.run_writer(CLEAN)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.text(), TOP + USER)
        self.assertEqual([self.text(b) for b in self.backups()], [before])

    def test_cleanup_dry_run_reports_damage_and_writes_nothing(self):
        before = TOP + marks("codex profiles")[0] + "\n" + USER
        self.write(before)
        p = self.run_writer(CLEAN + ["--dry-run"])
        self.assertIn("To fix", p.stdout + p.stderr)
        self.assertEqual(self.text(), before)
        self.assertEqual(self.backups(), [])

    def test_a_replaced_master_key_does_not_survive_in_the_backups(self):
        """Same rule as claude.json's backups: a device key retires the master.
        Up to v1.56.3 the blocks held the key itself. The run that replaces such a
        block may still use the master; the device key comes later, in a run that
        changes nothing in ~/.zshrc. The user's own setting is not ferry's."""
        master, device, own = "sk-made-up-master", "fk-made-up-device", "sk-made-up-own"
        (cs, ce), (xs, xe) = marks("claude profiles"), marks("codex profiles")
        self.write(f"export ANTHROPIC_AUTH_TOKEN={own}\n"
                   f"{cs}\n  ANTHROPIC_AUTH_TOKEN={master} \\\n{ce}\n"
                   f"{xs}\n  FERRY_CODEX_KEY='{master}' codex \\\n{xe}\n")

        def rewire(key):
            for cmd in ("claude", "codex"):
                p = self.run_writer([FERRY, cmd, "--wrappers", "--key", key] + LOCAL)
                self.assertEqual(p.returncode, 0, p.stderr)
                self.assertNotIn(key, p.stdout + p.stderr)

        rewire(master)
        self.assertNotIn(master, self.text())
        self.assertTrue(any(master in self.text(b) for b in self.backups()))  # control
        before, count = self.text(), len(self.backups())
        rewire(device)
        self.assertEqual((self.text(), len(self.backups())), (before, count))
        for path in [self.rc] + self.backups():
            self.assertNotIn(master, self.text(path), path)
            self.assertIn(own, self.text(path), path)


class CallerTest(RcCase):
    def test_install_finishes_the_rest_when_the_markers_are_damaged(self):
        """`ferry install` runs under `set -e`: a refused rc edit must not stop it
        before the ~/.local/bin links."""
        bindir = self.path("stub-bin")
        os.makedirs(bindir)
        uv = os.path.join(bindir, "uv")
        self.write("#!/bin/sh\nexit 0\n", uv)
        os.chmod(uv, 0o755)
        env = self.env()
        env["PATH"] = bindir + os.pathsep + env["PATH"]
        link = self.path(".local/bin/ferry")
        s, e = marks("opencode profiles")
        for shape, body, ok in (("damaged", f"{s}\nexport OLD=1\n", False),
                                ("healthy", f"{s}\nexport OLD=1\n{e}\n", True)):
            with self.subTest(shape=shape):
                if os.path.lexists(link):
                    os.unlink(link)
                self.write(TOP + body + USER)
                p = subprocess.run([FERRY, "install"], env=env, cwd=self.home, text=True,
                                   stdin=subprocess.DEVNULL, capture_output=True, timeout=180)
                out = p.stdout + p.stderr
                self.assertEqual(p.returncode == 0, ok, out)
                self.assertTrue(os.path.lexists(link), "install stopped early: " + out)
                self.assertIn("export KEEP=1", self.text())
                self.assertEqual("To fix" in out, not ok, out)

    def test_cleanup_keeps_a_comment_that_only_starts_like_the_banner(self):
        mine = "# LLM-Ferry Shortcut notes I wrote\n"
        self.write(TOP + mine + "# LLM-Ferry Shortcut\nalias host-code='old'\n" + USER)
        p = self.run_writer(CLEAN)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertEqual(self.text(), TOP + mine + USER)


class PipedScriptTest(RcCase):
    def test_piped_scripts_run_to_the_end(self):
        """`curl | zsh`: a helper call that read the inherited stdin would eat
        the rest of the script."""
        s, e = marks("opencode profiles")
        self.write(TOP + "alias host-code='old'\n" + f"{s}\nexport OLD=1\n{e}\n" + USER)
        for script, flags, last in ((cb.BOOTSTRAP, QUIET, "Install one later"),
                                    (cb.CLEANUP, [], "Open a NEW terminal")):
            with open(script) as f:
                p = subprocess.run(["zsh", "-s", "--"] + flags, stdin=f, env=self.env(),
                                   cwd=self.home, capture_output=True, text=True, timeout=180)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertIn(last, p.stdout)
            self.assertIn("export KEEP=1", self.text())
        self.assertEqual(self.text(), TOP + USER)


class SharedHelperTest(unittest.TestCase):
    def test_the_scripts_carry_the_same_helper_as_the_cli(self):
        """The client scripts are piped into zsh, so each carries its own copy."""
        pat = re.compile(r"^# --- ferry rc helper.*?^# --- end ferry rc helper ---$", re.M | re.S)
        copies = {}
        for rel in ("lib/ferry-rcblock.zsh", "client-bootstrap.sh", "client-cleanup.sh"):
            with open(os.path.join(REPO, rel)) as f:
                found = pat.findall(f.read())
            self.assertEqual(len(found), 1, rel)
            copies[rel] = found[0]
        self.assertEqual(len(set(copies.values())), 1, "the copies differ; edit all three")


if __name__ == "__main__":
    unittest.main()

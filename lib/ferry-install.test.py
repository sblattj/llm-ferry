#!/usr/bin/env python3
"""Stdlib unittest for the ~/.local/bin/ferry link `ferry install` makes (#12).

Run:  python3 lib/ferry-install.test.py

Inside a zsh function `$0` is the function's name, so the link used to point at
<current folder>/cmd_install. These tests run the REAL `ferry install` against a
throwaway $HOME, with a stub `uv` so nothing is downloaded.
"""
import importlib.util
import os
import shutil
import subprocess
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location(
    "clientbootstrap", os.path.join(REPO, "lib", "ferry-clientbootstrap.test.py"))
cb = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cb)

FERRY = os.path.join(REPO, "ferry")


class InstallLinkTest(cb.ClientHarness):
    def setUp(self):
        super().setUp()
        uv = os.path.join(self.bin, "uv")
        with open(uv, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(uv, 0o755)
        self.link = self.path(".local", "bin", "ferry")
        self.elsewhere = self.path("some folder")
        os.makedirs(self.elsewhere)

    def run_cmd(self, *cmd, cwd=None):
        env = self.env()
        env.pop("FERRY_LOCAL", None)  # never the model download
        return subprocess.run(cmd, env=env, cwd=cwd or self.home, text=True,
                              stdin=subprocess.DEVNULL, capture_output=True, timeout=180)

    def install(self, ferry, cwd=None):
        p = self.run_cmd(ferry, "install", cwd=cwd)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)

    def assert_link_works(self, target=FERRY):
        self.assertTrue(os.path.islink(self.link))
        self.assertEqual(os.readlink(self.link), os.path.realpath(target))
        self.assert_runs()

    def assert_runs(self):
        p = self.run_cmd(self.link, "help", "install", cwd=self.elsewhere)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("install", p.stdout)

    def test_link_points_at_the_real_file_from_any_folder(self):
        for cwd, ferry in ((self.home, FERRY), (self.elsewhere, FERRY), (REPO, "./ferry")):
            with self.subTest(cwd=cwd, ferry=ferry):
                if os.path.lexists(self.link):
                    os.unlink(self.link)
                self.install(ferry, cwd)
                self.assert_link_works()

    def test_install_through_an_existing_link(self):
        os.makedirs(os.path.dirname(self.link))
        os.symlink(FERRY, self.link)
        other = self.path("other-link")
        os.symlink(self.link, other)
        for ferry in (self.link, other):
            with self.subTest(ferry=ferry):
                self.install(ferry, self.elsewhere)
                self.assert_link_works()

    def test_install_run_as_zsh_ferry(self):
        """How client-to-host.sh runs it, from inside the checkout."""
        p = self.run_cmd("zsh", "ferry", "install", cwd=REPO)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assert_link_works()

    def test_a_copy_without_ferry_dash_beside_it(self):
        ferry = os.path.join(self.elsewhere, "ferry")
        shutil.copy2(FERRY, ferry)
        self.install(ferry)
        self.assert_link_works(ferry)
        self.assertFalse(os.path.lexists(self.path(".local", "bin", "ferry-dash")))

    def test_a_copy_already_at_the_link_path_is_kept(self):
        """A client has the single-file CLI itself at ~/.local/bin/ferry. Linking
        that path to itself would delete the only copy."""
        os.makedirs(os.path.dirname(self.link))
        shutil.copy2(FERRY, self.link)
        self.install(self.link, self.elsewhere)
        self.assertFalse(os.path.islink(self.link), "the CLI was replaced by a link")
        self.assert_runs()


if __name__ == "__main__":
    unittest.main()

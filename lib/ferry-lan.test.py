#!/usr/bin/env python3
"""Tests for `ferry lan` (lib/ferry-lan.zsh), driven through the BUILT ./ferry.

Every run gets a temp HOME and FERRY_LAN_FILE pointed into a temp dir, set in
the subprocess env dict, so the live ~/.config/ferry is never read or written.

Run: python3 lib/ferry-lan.test.py
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
FERRY = os.path.join(os.path.dirname(HERE), "ferry")


class LanCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ferry-lan-test-")
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.file = os.path.join(self.tmp, "conf", "lan.json")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def ferry(self, *args):
        env = dict(os.environ)
        env["HOME"] = self.home
        env["FERRY_LAN_FILE"] = self.file
        env.pop("FERRY_CLIENT", None)
        return subprocess.run(["zsh", FERRY, "lan", *args], env=env,
                              capture_output=True, text=True, timeout=60)

    def test_show_absent_prints_off(self):
        r = self.ferry("show")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("off", r.stdout)
        self.assertFalse(os.path.exists(self.file))

    def test_on_writes_valid_json_mode_0600(self):
        r = self.ferry("on", "--allow", "192.0.2.0/24,198.51.100.7", "--inflight", "2")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.file) as f:
            doc = json.load(f)
        self.assertEqual(doc["peers"], "keyed")
        self.assertEqual(doc["allow"], ["192.0.2.0/24", "198.51.100.7"])
        self.assertEqual(doc["peer_local_inflight"], 2)
        self.assertEqual(stat.S_IMODE(os.stat(self.file).st_mode), 0o600)
        left = [n for n in os.listdir(os.path.dirname(self.file)) if n != "lan.json"]
        self.assertEqual(left, [])
        s = self.ferry("show")
        self.assertEqual(s.returncode, 0, s.stderr)
        self.assertIn("192.0.2.0/24", s.stdout)

    def test_on_refuses_world(self):
        for bad in ("0.0.0.0/0", "::/0"):
            r = self.ferry("on", "--allow", bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertFalse(os.path.exists(self.file), bad)

    def test_on_refuses_wider_than_16(self):
        for bad in ("10.0.0.0/8", "192.0.2.0/24,10.0.0.0/8", "2000::/8"):
            r = self.ferry("on", "--allow", bad)
            self.assertNotEqual(r.returncode, 0, bad)
            self.assertIn("/16", r.stderr + r.stdout)
            self.assertFalse(os.path.exists(self.file), bad)

    def test_on_refuses_garbage_and_missing_allow(self):
        self.assertNotEqual(self.ferry("on", "--allow", "not-an-ip").returncode, 0)
        self.assertNotEqual(self.ferry("on").returncode, 0)
        self.assertNotEqual(
            self.ferry("on", "--allow", "192.0.2.0/24", "--inflight", "0").returncode, 0)
        self.assertFalse(os.path.exists(self.file))

    def test_off_removes(self):
        self.assertEqual(self.ferry("on", "--allow", "192.0.2.0/24").returncode, 0)
        r = self.ferry("off")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.file))
        self.assertIn("off", r.stdout.lower())
        self.assertEqual(self.ferry("off").returncode, 0)
        self.assertIn("off", self.ferry("show").stdout)

    def test_help(self):
        r = self.ferry("-h")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("ferry lan", r.stdout)


if __name__ == "__main__":
    unittest.main()

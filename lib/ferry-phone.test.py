#!/usr/bin/env python3
"""Stdlib unittest for reaching a client's tmux from a phone: `ferry tmux-key`,
`ferry advertise`, and the Blink/iOS line `ferry status` prints.

Run:  python3 lib/ferry-phone.test.py

Spawns the real built `ferry` with a throwaway $HOME. FERRY_IFADDRS_FILE stands in
for the interface table, so lan/zerotier resolve the same on every machine. Keys
are throwaway ed25519 pairs made with ssh-keygen in the scratch home.
"""
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FERRY = os.path.join(REPO, "ferry")
MARK = "ferry-tmux-key:"

IFADDRS = """en0 192.168.1.20
feth2212 10.147.17.5
bridge100 192.168.64.1
utun3 10.8.0.2
"""


class PhoneTestBase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ferry-phone-home-")
        self.tmp = tempfile.mkdtemp(prefix="ferry-phone-tmp-")
        self.addCleanup(shutil.rmtree, self.home, ignore_errors=True)
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        os.makedirs(os.path.join(self.tmp, "ferry-logs"), exist_ok=True)
        self.cfg = os.path.join(self.home, ".config", "ferry")
        os.makedirs(self.cfg, exist_ok=True)
        self.store = os.path.join(self.cfg, "tmux-keys")
        self.sshd_ak = os.path.join(self.cfg, "tmux-sshd", "authorized_keys")
        self.system_ak = os.path.join(self.home, ".ssh", "authorized_keys")
        self.ifaddrs = os.path.join(self.home, "ifaddrs")
        with open(self.ifaddrs, "w") as f:
            f.write(IFADDRS)
        self.extra_env = {}

    def ferry(self, *args, stdin=None):
        e = os.environ.copy()
        e["HOME"] = self.home
        e["TMPDIR"] = self.tmp
        e["FERRY_IFADDRS_FILE"] = self.ifaddrs
        for k in ("FERRY_ADVERTISE", "FERRY_ZT_IFACE"):
            e.pop(k, None)
        e.update(self.extra_env)
        return subprocess.run(["zsh", FERRY, *args], env=e, capture_output=True,
                              text=True, timeout=60, input=stdin)

    def key(self, comment="blink@iphone"):
        path = os.path.join(self.home, f"k-{len(os.listdir(self.home))}")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", comment, "-f", path],
                       check=True)
        with open(path + ".pub") as f:
            pub = f.read().strip()
        return path + ".pub", pub

    def lines(self, path):
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [l for l in f.read().splitlines() if l.strip()]

    def blob(self, pub):
        return pub.split()[1]


class TmuxKeyTest(PhoneTestBase):
    def test_add_is_idempotent(self):
        path, pub = self.key()
        r1 = self.ferry("tmux-key", "add", path)
        self.assertEqual(r1.returncode, 0, r1.stdout)
        self.assertIn("Trusted blink@iphone", r1.stdout)
        r2 = self.ferry("tmux-key", "add", path)
        self.assertEqual(r2.returncode, 0, r2.stdout)
        self.assertIn("Already trusted", r2.stdout)
        r3 = self.ferry("tmux-key", "add", pub, "--name", "other-name")
        self.assertIn("Already trusted", r3.stdout)
        self.assertEqual(self.lines(self.store),
                         [f"ssh-ed25519 {self.blob(pub)} {MARK}blink@iphone"])

    def test_store_is_private(self):
        path, _ = self.key()
        self.ferry("tmux-key", "add", path)
        self.assertEqual(stat.S_IMODE(os.stat(self.store).st_mode), 0o600)

    def test_add_takes_the_key_as_text_words_or_stdin(self):
        _, pub = self.key("a")
        self.assertEqual(self.ferry("tmux-key", "add", pub).returncode, 0)
        _, pub2 = self.key("b")
        self.assertEqual(self.ferry("tmux-key", "add", *pub2.split()).returncode, 0)
        _, pub3 = self.key("c")
        self.assertEqual(self.ferry("tmux-key", "add", "-", stdin=pub3 + "\n").returncode, 0)
        self.assertEqual([l.split()[-1] for l in self.lines(self.store)],
                         [MARK + "a", MARK + "b", MARK + "c"])

    def test_bad_input_is_refused(self):
        path, pub = self.key()
        priv = path[:-4]
        cases = {
            "private key file": (priv,),
            "options prefix": ('command="sh" ' + pub,),
            "two keys": ("-",),
            "garbage": ("not-a-key",),
            "wrong body": ("ssh-ed25519 " + "QUFBQUFBQUFBQUFBQUFBQUFBQUFBQUFB"),
        }
        for what, args in cases.items():
            with self.subTest(what):
                args = args if isinstance(args, tuple) else (args,)
                r = self.ferry("tmux-key", "add", *args, stdin=(pub + "\n" + pub + "\n") if args == ("-",) else None)
                self.assertEqual(r.returncode, 1, r.stdout)
                self.assertIn("Error:", r.stdout)
        self.assertEqual(self.lines(self.store), [])

    def test_a_name_held_by_another_key_is_refused(self):
        p1, _ = self.key("same")
        p2, _ = self.key("same")
        self.assertEqual(self.ferry("tmux-key", "add", p1).returncode, 0)
        r = self.ferry("tmux-key", "add", p2)
        self.assertEqual(r.returncode, 1)
        self.assertIn("already belongs to another key", r.stdout)
        self.assertEqual(self.ferry("tmux-key", "add", p2, "--name", "ipad").returncode, 0)
        self.assertEqual(len(self.lines(self.store)), 2)

    def test_list_shows_name_and_fingerprint(self):
        path, _ = self.key()
        self.ferry("tmux-key", "add", path)
        fp = subprocess.run(["ssh-keygen", "-l", "-f", path], capture_output=True, text=True).stdout.split()[1]
        r = self.ferry("tmux-key", "list")
        self.assertEqual(r.returncode, 0)
        self.assertRegex(r.stdout, rf"blink@iphone\s+{re.escape(fp)}\s+no-sudo sshd")

    def test_revoke_by_name_fingerprint_or_key_and_it_is_idempotent(self):
        for how in ("name", "fingerprint", "key"):
            with self.subTest(how):
                path, pub = self.key(f"k-{how}")
                self.ferry("tmux-key", "add", path)
                fp = subprocess.run(["ssh-keygen", "-l", "-f", path], capture_output=True,
                                    text=True).stdout.split()[1]
                target = {"name": f"k-{how}", "fingerprint": fp, "key": pub}[how]
                r = self.ferry("tmux-key", "revoke", target)
                self.assertEqual(r.returncode, 0, r.stdout)
                self.assertIn("Revoked", r.stdout)
                self.assertEqual(self.lines(self.store), [])
                again = self.ferry("tmux-key", "revoke", target)
                self.assertEqual(again.returncode, 1)
                self.assertIn("no ferry tmux key matches", again.stdout)
                self.assertEqual(self.lines(self.store), [])

    def test_a_running_sshd_file_is_rewritten_keeping_the_host_key(self):
        os.makedirs(os.path.dirname(self.sshd_ak), mode=0o700)
        host = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGhvc3QtZmVycnkta2V5LXN0YW5kLWluLXh4eHg ferry-tmux@host"
        with open(self.sshd_ak, "w") as f:
            f.write(host + "\n")
        path, pub = self.key()
        r = self.ferry("tmux-key", "add", path)
        self.assertIn("no restart", r.stdout)
        self.assertEqual(self.lines(self.sshd_ak),
                         [host, f"ssh-ed25519 {self.blob(pub)} {MARK}blink@iphone"])
        self.ferry("tmux-key", "revoke", "blink@iphone")
        self.assertEqual(self.lines(self.sshd_ak), [host])

    def test_without_a_sshd_dir_nothing_is_created_there(self):
        path, _ = self.key()
        r = self.ferry("tmux-key", "add", path)
        self.assertIn("when it next starts", r.stdout)
        self.assertFalse(os.path.exists(self.sshd_ak))

    def test_system_mode_marks_its_lines_and_leaves_yours_alone(self):
        os.makedirs(os.path.dirname(self.system_ak), mode=0o700)
        _, mine = self.key("my-laptop")
        _, shared = self.key("shared")
        original = [f"from=\"10.0.0.0/8\" {mine}", shared]
        with open(self.system_ak, "w") as f:
            f.write("\n".join(original) + "\n")
        path, pub = self.key()
        r = self.ferry("tmux-key", "add", path, "--system")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.lines(self.system_ak),
                         original + [f"ssh-ed25519 {self.blob(pub)} {MARK}blink@iphone"])
        # Twice: no duplicate line.
        self.ferry("tmux-key", "add", path, "--system")
        self.assertEqual(len(self.lines(self.system_ak)), 3)
        self.assertIn("system sshd", self.ferry("tmux-key", "list").stdout)
        # A key you already trust by hand is neither duplicated nor removed.
        sharedp = os.path.join(self.home, "shared.pub")
        with open(sharedp, "w") as f:
            f.write(shared + "\n")
        r = self.ferry("tmux-key", "add", sharedp, "--system")
        self.assertIn("ferry did not write; left alone", r.stdout)
        r = self.ferry("tmux-key", "revoke", "shared")
        self.assertIn("ferry did not write", r.stdout)
        r = self.ferry("tmux-key", "revoke", "blink@iphone")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertEqual(self.lines(self.system_ak), original)
        self.assertEqual(stat.S_IMODE(os.stat(self.system_ak).st_mode), 0o600)

    def test_without_system_the_system_file_is_never_touched(self):
        path, _ = self.key()
        self.ferry("tmux-key", "add", path)
        self.ferry("tmux-key", "revoke", "blink@iphone")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".ssh")))

    def test_user_sshd_start_renders_host_key_plus_store(self):
        # _tmux_user_sshd_start calls `_tmux_keys_py render <hostkey>`; the render
        # replaces whatever was there (a stale phone key from an older run included).
        path, pub = self.key()
        self.ferry("tmux-key", "add", path)
        src = open(FERRY).read()
        self.assertIn('_tmux_keys_py render "$pubkey" || return 1', src)
        host = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGhvc3QtZmVycnkta2V5LXN0YW5kLWluLXh4eHg ferry-tmux@host"
        os.makedirs(os.path.dirname(self.sshd_ak), mode=0o700)
        with open(self.sshd_ak, "w") as f:
            f.write("ssh-ed25519 AAAAstale ferry-tmux-key:gone\n")
        e = os.environ.copy(); e.update(HOME=self.home, TMPDIR=self.tmp)
        r = subprocess.run(["zsh", "-c", f'source <(sed -n "/^_tmux_keys_py()/,/^}}/p" {FERRY}); '
                            f'TMUX_KEYS_FILE="$HOME/.config/ferry/tmux-keys"; '
                            f'TMUX_SSHD_DIR="$HOME/.config/ferry/tmux-sshd"; _tmux_keys_py render "{host}"'],
                           env=e, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.lines(self.sshd_ak),
                         [host, f"ssh-ed25519 {self.blob(pub)} {MARK}blink@iphone"])


class AdvertiseTest(PhoneTestBase):
    def resolve(self, choice):
        return self.ferry("status", "--advertise", choice)

    def test_lan_skips_zerotier_bridges_and_tunnels(self):
        with open(self.ifaddrs, "w") as f:
            f.write("feth2212 10.147.17.5\nbridge100 192.168.64.1\nutun3 10.8.0.2\nen0 192.168.1.20\n")
        r = self.ferry("advertise")
        self.assertIn("lan: 192.168.1.20", r.stdout)
        self.assertIn("zerotier: 10.147.17.5", r.stdout)

    def test_zt_interface_names(self):
        for ifc in ("feth2212", "zt5u4yxxxx", "ztabcdef12"):
            with self.subTest(ifc):
                with open(self.ifaddrs, "w") as f:
                    f.write(f"en0 192.168.1.20\n{ifc} 10.147.17.5\n")
                self.assertIn("zerotier: 10.147.17.5", self.ferry("advertise").stdout)
        with open(self.ifaddrs, "w") as f:
            f.write("en0 192.168.1.20\nfethx 10.147.17.5\nmyzt 10.9.9.9\n")
        self.assertIn("zerotier: none", self.ferry("advertise").stdout)
        self.extra_env["FERRY_ZT_IFACE"] = "myzt"
        self.assertIn("zerotier: 10.9.9.9", self.ferry("advertise").stdout)

    def test_choice_is_saved_and_auto_forgets_it(self):
        r = self.ferry("advertise", "zerotier")
        self.assertEqual(r.returncode, 0, r.stdout)
        self.assertIn("zerotier -> 10.147.17.5", r.stdout)
        with open(os.path.join(self.cfg, "advertise")) as f:
            self.assertEqual(f.read().strip(), "zerotier")
        self.assertIn("advertise: zerotier -> 10.147.17.5", self.ferry("advertise").stdout)
        self.ferry("advertise", "auto")
        self.assertFalse(os.path.exists(os.path.join(self.cfg, "advertise")))

    def test_a_literal_ip_and_bad_values(self):
        self.assertIn("-> 100.64.1.2", self.ferry("advertise", "100.64.1.2").stdout)
        for bad in ("lna", "300.1.1.1", "0.0.0.0", "host.local"):
            with self.subTest(bad):
                r = self.ferry("advertise", bad)
                self.assertEqual(r.returncode, 1, r.stdout)
        with open(os.path.join(self.cfg, "advertise")) as f:
            self.assertEqual(f.read().strip(), "100.64.1.2", "a refused value must not overwrite")

    def test_zerotier_missing_never_falls_back_to_the_lan(self):
        with open(self.ifaddrs, "w") as f:
            f.write("en0 192.168.1.20\n")
        r = self.ferry("advertise", "zerotier")
        self.assertIn("does not resolve right now", r.stdout)
        r = self.ferry("advertise")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("unresolved", r.stdout)
        self.assertNotIn("zerotier -> 192.168", r.stdout)

    def test_env_overrides_the_saved_choice(self):
        self.ferry("advertise", "lan")
        self.extra_env["FERRY_ADVERTISE"] = "zerotier"
        self.assertIn("zerotier -> 10.147.17.5", self.ferry("advertise").stdout)


def status_tmux_block():
    """The tmux-clients heredoc of cmd_status (the one that prints Blink lines)."""
    src = open(FERRY).read()
    body = src[src.index("cmd_status() {"):]
    i = body.index('print(">>> tmux clients (ssh through the relay):")')
    start = body.rindex("<<'PYEOF'", 0, i)
    block = body[start:].split("\n", 1)[1]
    return block.split("\nPYEOF", 1)[0]


class StatusBlinkLineTest(unittest.TestCase):
    def run_block(self, state, choice="zerotier", ip="10.147.17.5", rc="0"):
        d = tempfile.mkdtemp(prefix="ferry-phone-status-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        p = os.path.join(d, "state.json")
        with open(p, "w") as f:
            json.dump(state, f)
        return subprocess.run(["python3", "-c", status_tmux_block(), p, choice, ip, rc],
                              capture_output=True, text=True).stdout

    def seat(self, **kw):
        e = {"client": "192.168.1.30", "label": "work-laptop", "kind": "tmux", "since": "x",
             "bind": "0.0.0.0", "user": "alice", "sshd": "user"}
        e.update(kw)
        return e

    def test_one_paste_ready_line_per_client(self):
        out = self.run_block({"8101": self.seat(), "8102": self.seat(label="mini", user="bob"),
                              "4290": {"kind": "tcp", "bind": "0.0.0.0"}})
        self.assertIn("Blink/iOS (zerotier):  ssh -p 8101 alice@10.147.17.5", out)
        self.assertIn("Blink/iOS (zerotier):  ssh -p 8102 bob@10.147.17.5", out)
        self.assertEqual(out.count("Blink/iOS"), 2)

    def test_multi_bind_including_the_ip_gets_a_line(self):
        out = self.run_block({"8101": self.seat(bind="192.168.1.20", binds=["192.168.1.20", "10.147.17.5"])})
        self.assertIn("ssh -p 8101 alice@10.147.17.5", out)

    def test_a_bind_that_excludes_the_ip_says_so(self):
        out = self.run_block({"8101": self.seat(bind="192.168.1.20", binds=["192.168.1.20"])})
        self.assertNotIn("ssh -p", out)
        self.assertIn("the relay binds 192.168.1.20, not 10.147.17.5", out)

    def test_unresolved_advertise_prints_why_and_no_line(self):
        out = self.run_block({"8101": self.seat()}, ip="no ZeroTier address", rc="1")
        self.assertNotIn("ssh -p", out)
        self.assertIn("advertise 'zerotier' does not resolve", out)

    def test_a_hostile_user_is_not_printed(self):
        out = self.run_block({"8101": self.seat(user="x;rm -rf ~")})
        self.assertIn("ssh -p 8101 <user>@10.147.17.5", out)


class TmuxDialAddressTest(PhoneTestBase):
    """`ferry tmux` dials loopback when the port listens there, else its first bind."""

    def argv(self, entry):
        with open(os.path.join(self.cfg, "relay-published.json"), "w") as f:
            json.dump({"8101": entry}, f)
        r = self.ferry("tmux", "--print")
        self.assertEqual(r.returncode, 0, r.stdout)
        return r.stdout.strip()

    def test_dial_address(self):
        base = {"client": "x", "label": "lap", "kind": "tmux", "since": "x", "user": "alice"}
        self.assertIn("alice@127.0.0.1", self.argv(dict(base, bind="0.0.0.0")))
        self.assertIn("alice@127.0.0.1", self.argv(dict(base, bind="192.168.1.20",
                                                        binds=["192.168.1.20", "127.0.0.1"])))
        self.assertIn("alice@192.168.1.20", self.argv(dict(base, bind="192.168.1.20",
                                                           binds=["192.168.1.20", "10.147.17.5"])))
        self.assertIn("alice@192.168.1.20", self.argv(dict(base, bind="192.168.1.20")))


if __name__ == "__main__":
    unittest.main(verbosity=2)

#!/usr/bin/env python3
"""Stdlib unittest for `ferry auth-copilot` and the Copilot line in `ferry status`.

Run:  python3 lib/ferry-auth-copilot.test.py

lib/ferry-auth-copilot.zsh is a thin wrapper over front/ferry_copilot_auth.py
(tested on its own in lib/ferry-copilot-provider.test.py). This file checks the
zsh side: dispatch through the built `ferry`, exit codes, that no token reaches
stdout or stderr, and that `ferry status` prints its Copilot line only when the
host uses the provider. Nothing here talks to GitHub: the signed-in state is
written straight into a throwaway token dir, and only `status`, `logout` and
`--help` run (none of them make a network call).
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FERRY = os.path.join(REPO, "ferry")
FRONT = os.path.join(REPO, "front")
CORE = os.path.join(REPO, "lib", "ferry-core.zsh")
MODULE = os.path.join(REPO, "lib", "ferry-auth-copilot.zsh")
SERVE = os.path.join(REPO, "lib", "ferry-serve.zsh")

GH = "ghu_SENTINELgithubToken0001"
CP = "tid=SENTINEL;exp=1;sku=copilot_individual;8kp=1:SENTINELsig"


class Case(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="ferry-auth-copilot-")
        self.cdir = os.path.join(self.home, ".config", "ferry", "copilot")
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("FERRY_", "GITHUB_COPILOT"))}
        self.env.update({"HOME": self.home, "FERRY_COPILOT_DIR": self.cdir,
                         # Any accidental network call fails fast instead of reaching GitHub.
                         "FERRY_COPILOT_GITHUB_URL": "http://127.0.0.1:9",
                         "FERRY_COPILOT_GITHUB_API": "http://127.0.0.1:9"})

    def tearDown(self):
        shutil.rmtree(self.home, True)

    def sign_in(self, copilot_token=True):
        sys.path.insert(0, FRONT)
        try:
            import ferry_copilot_auth as A
        finally:
            sys.path.remove(FRONT)
        A.save_github_token(GH, self.cdir, login="octocat", source="test")
        if copilot_token:
            with open(os.path.join(self.cdir, "copilot-token.json"), "w") as f:
                json.dump({"token": CP, "fetched_at": int(time.time()),
                           "expires_at": int(time.time()) + 1500, "refresh_in": 1200,
                           "endpoints": {"api": "https://api.example.invalid"},
                           "sku": "copilot_individual", "gh": A._gh_id(GH)}, f)

    def ferry(self, *args, stdin=None):
        return subprocess.run([FERRY, *args], env=self.env, capture_output=True, text=True,
                              input=stdin, timeout=60)

    def zsh(self, script):
        src = "source %s; source %s; %s" % (CORE, MODULE, script)
        return subprocess.run(["zsh", "-c", src], env=self.env, capture_output=True,
                              text=True, timeout=60)

    def no_secret(self, p):
        for s in (GH, CP, "SENTINEL"):
            self.assertNotIn(s, p.stdout + p.stderr)


class TestAuthCopilotCommand(Case):
    def test_help_names_every_subcommand_and_the_other_copilot_command(self):
        p = self.ferry("auth-copilot", "--help")
        self.assertEqual(p.returncode, 0, p.stderr)
        for word in ("login", "import", "status", "refresh", "models", "logout",
                     "github_copilot/", "~/.config/ferry/copilot", "ferry copilot"):
            self.assertIn(word, p.stdout)

    def test_no_subcommand_prints_usage_and_fails(self):
        p = self.ferry("auth-copilot")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("ferry auth-copilot login", p.stdout)

    def test_unknown_subcommand(self):
        p = self.ferry("auth-copilot", "frobnicate")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("Unknown subcommand", p.stderr)

    def test_top_level_usage_lists_it(self):
        p = self.ferry("--help")
        self.assertIn("auth-copilot", p.stdout + p.stderr)

    def test_status_signed_out_exits_2_with_the_login_hint(self):
        p = self.ferry("auth-copilot", "status")
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("ferry auth-copilot login", p.stdout + p.stderr)
        self.assertFalse(os.path.exists(self.cdir), "status must not create the token dir")

    def test_status_signed_in_shows_login_and_no_token(self):
        self.sign_in()
        p = self.ferry("auth-copilot", "status")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("signed in as octocat", p.stdout)
        self.no_secret(p)
        pj = self.ferry("auth-copilot", "status", "--json")
        self.assertEqual(pj.returncode, 0, pj.stderr)
        st = json.loads(pj.stdout)
        self.assertTrue(st["signed_in"])
        self.assertTrue(st["copilot_token_valid"])
        self.no_secret(pj)

    def test_logout_removes_the_tokens(self):
        self.sign_in()
        p = self.ferry("auth-copilot", "logout")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.cdir, "github-token")))
        self.assertFalse(os.path.exists(os.path.join(self.cdir, "copilot-token.json")))
        self.assertEqual(self.ferry("auth-copilot", "status").returncode, 2)

    def test_missing_engine_is_a_clear_error(self):
        self.env["FERRY_COPILOT_AUTH_PY"] = os.path.join(self.home, "nope.py")
        p = self.ferry("auth-copilot", "status")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("engine missing", p.stderr)


class TestStatusLine(Case):
    def line(self, cfg=""):
        return self.zsh("_ferry_copilot_status_line %s" % (cfg or "''"))

    def test_silent_when_the_host_does_not_use_copilot(self):
        cfg = os.path.join(self.home, "litellm.yaml")
        with open(cfg, "w") as f:
            f.write("model_list:\n  - model_name: heavy\n    litellm_params:\n      model: openrouter/x\n")
        for p in (self.line(), self.line(cfg)):
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertEqual(p.stdout, "")
            self.assertEqual(p.stderr, "")

    def test_commented_example_lanes_do_not_count(self):
        # A config seeded from litellm-route-example.yaml carries the Copilot
        # lanes commented out; that host does not use Copilot.
        cfg = os.path.join(self.home, "litellm.yaml")
        shutil.copy(os.path.join(REPO, "litellm-route-example.yaml"), cfg)
        self.assertIn("github_copilot/", open(cfg).read())
        p = self.line(cfg)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "")

    def test_quoted_model_counts(self):
        cfg = os.path.join(self.home, "litellm.yaml")
        with open(cfg, "w") as f:
            f.write("model_list:\n  - model_name: c\n    litellm_params:\n"
                    "      model: \"github_copilot/gpt-4.1\"\n")
        self.assertIn("Copilot:", self.line(cfg).stdout)

    def test_signed_out_but_configured(self):
        cfg = os.path.join(self.home, "litellm.yaml")
        with open(cfg, "w") as f:
            f.write("model_list:\n  - model_name: copilot-gpt\n    litellm_params:\n"
                    "      model: github_copilot/gpt-4.1\n")
        p = self.line(cfg)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("Copilot:", p.stdout)
        self.assertIn("not signed in", p.stdout)
        self.assertIn("ferry auth-copilot login", p.stdout)

    def test_signed_in_without_config(self):
        self.sign_in()
        p = self.line()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("signed in as octocat", p.stdout)
        self.no_secret(p)

    def test_cmd_status_calls_it_in_the_built_ferry(self):
        # The host branch of cmd_status probes live ports, so it is not run
        # here; check the built monolith wires the call, guarded so a build
        # without the module still runs.
        src = open(FERRY).read()
        body = src[src.index("cmd_status() {"):]
        body = body[:body.index("\n}\n")]
        self.assertIn('(( $+functions[_ferry_copilot_status_line] )) && '
                      '_ferry_copilot_status_line "${FERRY_ROUTE_CONFIG:-$DEFAULT_ROUTE_CONFIG}"', body)
        self.assertIn("_ferry_copilot_status_line() {", src)


if __name__ == "__main__":
    unittest.main(verbosity=2)

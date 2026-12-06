#!/usr/bin/env python3
"""Stdlib unittest for `ferry opencode` — the opencode config takeover.

Run:  python3 lib/ferry-integrate.test.py

`ferry opencode` is now the ONLY thing that writes an opencode config; the
client bootstrap used to json.dump the two ferry profiles from scratch on every
run, which silently ate any agent / permission / mcp block the user had added.
The takeover it performs is deliberately narrow, and each half of that narrowness
is a bug someone already hit:

  * `model` and `small_model` are ferry's and get replaced outright.
  * Inside `agent`, ferry owns its own pins and nothing else (issue #9). A
    `ferry/...` model on an agent ferry manages is ferry's, whatever lane it
    names, so a stale pin still updates: a client carried a `compaction` pin
    naming a retired vendor model for months after that lane was re-pointed,
    resolving only through a `hidden: true` back-compat alias that /v1/models
    does not advertise. Other agents, other keys on ferry's agents (permission
    rules above all) and models from another provider stay.
  * `permission` becomes "allow" only when the config has none.
  * EVERY other key is left alone. Nuking a user's mcp/lsp/theme block is the
    regression this file exists to catch.
  * `provider.ferry.models` declares exactly the LANE PAIR, never the served
    catalogue. The host advertises the router-only fallback deployments too;
    those are reached on overflow, not by a client picking one out of a menu,
    and a real model id must never reach a client config.
  * A snapshot of the previous file is written first, so the takeover is
    reversible — and it is written as .jsonc because opencode's schema sets
    allowComments/allowTrailingCommas, so a hand-maintained config legitimately
    carries comments that the json.dump rewrite cannot round-trip.

TestPhantomScoutPin guards a different class of bug: ferry pinned an `agent.scout`
that opencode has never had. It cost nothing and did nothing, which is why it
survived so long — an unknown key just lands in `agent`'s additionalProperties.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from unittest import mock
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FERRY = os.path.join(REPO, "ferry")

# A representative host catalogue: the cloud role lanes plus selectable medium
# and the router-only
# fallback deployments that sit behind them. Only the roles may reach a config.
# `super-flash` is omitted to exercise hosts whose catalogue does not advertise
# every usable lane; title/summary must still wire up.
CATALOGUE = ["heavy", "medium", "orch-fallback-1", "orch-fallback-2", "orch-fallback-3",
             "flash", "flash-fallback-1", "flash-fallback-2", "flash-fallback-3",
             "local-orch", "local-sub"]

BUILTIN_AGENTS = {"build", "plan", "general", "explore",
                  "title", "summary", "compaction"}
# Not opencode built-ins: ferry declares these two itself, as subagents, to
# replace the disabled `general` worker.
CUSTOM_AGENTS = {"light", "standard"}

# Cloud defaults put `standard` on medium when a modern host advertises it,
# `light` and explore on flash, and compaction/housekeeping on super-flash.
# Older/unreachable hosts drop standard back to flash; local keeps its two GPU
# lanes and shares local-sub across every worker.
DRIVER_AGENTS = ("build", "plan")
LIGHT_AGENTS = ("light",)
STANDARD_AGENTS = ("standard",)
DISABLED_AGENTS = ("general",)
EXPLORE_AGENTS = ("explore",)
COMPACTION_AGENTS = ("compaction",)
HOUSE_AGENTS = ("title", "summary")
# The agents that carry a model and are NOT the driver. `general` is absent on
# purpose: it is disabled, so it has no model key at all.
WORKER_AGENTS = LIGHT_AGENTS + STANDARD_AGENTS + EXPLORE_AGENTS
NON_DRIVER_AGENTS = WORKER_AGENTS + COMPACTION_AGENTS + HOUSE_AGENTS

# opencode's task tool advertises each non-primary agent to the driver as
# "- <name>: <description>", so the complexity band has to live in the
# description text. These strings are the routing contract; assert them
# verbatim, because a paraphrase that loses the numeric band silently stops the
# driver from routing.
LIGHT_DESC = ("Worker for tasks rated 0-50 of 100 complexity: exploration "
              "follow-ups, small fixes, easy implementation, mechanical edits "
              "with clear instructions. Full tool access. Default worker; use "
              "standard only when the task clearly needs deeper judgment.")
STANDARD_DESC = ("Worker for tasks rated 51-100 of 100 complexity: multi-file "
                 "implementation, ambiguous debugging, design judgment. Full "
                 "tool access. Use light for anything rated 50 or below.")

SNAP_RE = re.compile(r"^[^/]+\.\d{8}T\d{6}Z(-\d+)?\.jsonc$")


class _ModelsHandler(BaseHTTPRequestHandler):
    # The Authorization header of the most recent request, for the auth tests.
    # Reset to None before every observed call so a stale value cannot pass.
    LAST_AUTH = None

    def do_GET(self):
        type(self).LAST_AUTH = self.headers.get("Authorization")
        if self.path != "/v1/models":
            self.send_error(404)
            return
        body = json.dumps({"data": [{"id": m} for m in CATALOGUE]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):        # keep the test output clean
        pass


class FerryOpencodeCase(unittest.TestCase):
    """Base: a fake host catalogue plus a scratch dir, and a runner."""

    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
        cls.port = cls.srv.server_address[1]
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ferry-oc-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.cfg = os.path.join(self.dir, "opencode.json")
        # HERMETIC BY DEFAULT. Since v1.30.1 `ferry opencode` reads
        # XDG_CONFIG_HOME (to decide whether the config it is writing IS the
        # global takeover target, and so whether to mirror the entry into
        # tui.json) and XDG_CACHE_HOME (to purge orphaned per-spec package
        # directories). Inheriting the author's real ones would let the suite
        # write into ~/.config/opencode and delete out of ~/.cache/opencode.
        # XDG_DATA_HOME joined them in v1.30.3: it is where ferry keeps the
        # colon-free COPY of the goal plugin that tui.json points at, and an
        # inherited one would both rewrite the author's real copy and decide
        # these cases' tui.json entries from a directory the test never wrote.
        # $HOME joined them in v1.32.0, and it is the one that could not be
        # fixed by the caller: `ferry opencode` now copies the
        # using-the-goal-plugin skill to $HOME/.config/opencode/skill/, a GLOBAL
        # path no --config can redirect. Inheriting the author's real HOME would
        # have every case in this file overwrite the skill on the machine
        # running the suite - and would keep reading the author's real
        # ~/.config/ferry/client.json for the master key, which is why the
        # eleven cases that already cared passed an explicit home=.
        self.xdg_config = os.path.join(self.dir, "xdg-config")
        self.xdg_cache = os.path.join(self.dir, "xdg-cache")
        self.xdg_data = os.path.join(self.dir, "xdg-data")
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.xdg_config, exist_ok=True)
        os.makedirs(self.xdg_cache, exist_ok=True)
        os.makedirs(self.xdg_data, exist_ok=True)
        os.makedirs(self.home, exist_ok=True)
        # The plugin spec depends on the installed opencode's major version
        # (issue #10), so the one on the author's PATH must not decide it.
        self.oc1bin = os.path.join(self.dir, "oc1bin")
        os.makedirs(self.oc1bin, exist_ok=True)
        oc1 = os.path.join(self.oc1bin, "opencode")
        with open(oc1, "w") as f:
            f.write("#!/bin/sh\necho 1.19.0\n")
        os.chmod(oc1, 0o755)

    def packages_root(self):
        return os.path.join(self.xdg_cache, "opencode", "packages")

    def run_ferry(self, *extra, config=None, port=None, home=None,
                  install=False, cache=None, xdg_config=None, xdg_data=None,
                  env_extra=None, ferry_bin=None):
        cfg = config or self.cfg
        # ferry_bin runs a COPY of the built CLI from somewhere else, which is
        # the only way to move $APP_DIR: ferry derives it from ${0:A}, and :A
        # resolves symlinks, so a symlink into the repo would resolve straight
        # back to the repo. TestGoalSkillInstall needs that to build a checkout
        # with - and without - the skill file.
        cmd = ["zsh", ferry_bin or FERRY, "opencode", "--host", "127.0.0.1",
               "--port", str(port if port is not None else self.port),
               "--config", cfg, *extra]
        # The pre-install pass shells out to the real `opencode`; every case
        # that is not ABOUT it opts out, or the suite would hit the network.
        if not install and "--no-install" not in extra:
            cmd.append("--no-install")
        # env -u OPENCODE_CONFIG equivalent: the command honours it as the
        # default target, and an inherited one would silently redirect the write.
        skip = {"OPENCODE_CONFIG", "OPENCODE_TUI_CONFIG"}
        env = {k: v for k, v in os.environ.items() if k not in skip}
        env["XDG_CONFIG_HOME"] = xdg_config or self.xdg_config
        env["XDG_CACHE_HOME"] = cache or self.xdg_cache
        env["XDG_DATA_HOME"] = xdg_data or self.xdg_data
        env["HOME"] = home if home is not None else self.home
        env["PATH"] = self.oc1bin + os.pathsep + env.get("PATH", "")
        if env_extra:
            env.update(env_extra)
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                              cwd=REPO, timeout=180)
        self.assertEqual(proc.returncode, 0,
                         f"ferry opencode failed:\n{proc.stdout}\n{proc.stderr}")
        return proc.stdout

    def read(self, config=None):
        with open(config or self.cfg) as f:
            return json.load(f)

    def snapshots(self):
        return sorted(f for f in os.listdir(self.dir) if SNAP_RE.match(f))


class TestTakeoverScope(FerryOpencodeCase):
    """model, small_model and ferry's own agent pins are ferry's; the rest is
    the user's."""

    USER_CONFIG = {
        "$schema": "https://opencode.ai/config.json",
        "theme": "tokyonight",
        "username": "someone",
        "permission": {"bash": "ask", "edit": "ask"},
        "model": "anthropic/claude-opus-4",
        "small_model": "ferry/retired-vendor-model",
        "mcp": {"context7": {"type": "local", "command": ["npx", "ctx7"]}},
        "lsp": {"typescript": {"disabled": False}},
        "agent": {
            "build": {"model": "ferry/orch"},
            "compaction": {"model": "ferry/retired-vendor-model"},
            "scout": {"model": "ferry/flash"},
            "my-custom-agent": {"model": "ferry/flash", "prompt": "be terse"},
        },
    }

    def setUp(self):
        super().setUp()
        with open(self.cfg, "w") as f:
            json.dump(self.USER_CONFIG, f)

    def test_unrelated_keys_survive_untouched(self):
        self.run_ferry()
        cfg = self.read()
        for key in ("theme", "username", "mcp", "lsp"):
            self.assertEqual(cfg[key], self.USER_CONFIG[key],
                             f"takeover clobbered the user's {key!r}")

    def test_extra_lanes_stay_in_the_picker(self):
        # A host config declares the GPU pair so it is selectable without a hand
        # edit. Rebuilding provider.ferry.models wholesale deleted them, and the
        # deletion was invisible — the command still reported success, and the
        # lanes still resolved if you typed one, they were just gone from the UI.
        with open(self.cfg, "w") as f:
            json.dump({**self.USER_CONFIG, "provider": {"ferry": {"models": {
                "orch": {}, "local-orch": {}, "local-sub": {},
            }}}}, f)
        out = self.run_ferry()
        models = self.read()["provider"]["ferry"]["models"]
        self.assertEqual(set(models),
                         {"heavy", "medium", "flash", "super-flash", "orch",
                          "local-orch", "local-sub"})
        self.assertIn("Kept in picker", out)

    def test_a_hand_written_lane_label_is_preserved(self):
        # The label is the human's, on a lane ferry pins and on one it does not.
        # /v1/models carries only the lane id, so ferry has no better label to
        # offer and must never overwrite one.
        with open(self.cfg, "w") as f:
            json.dump({**self.USER_CONFIG, "provider": {"ferry": {"models": {
                "heavy": {"name": "heavy - driver"},
                "local-sub": {"name": "local-sub - this GPU"},
            }}}}, f)
        self.run_ferry()
        models = self.read()["provider"]["ferry"]["models"]
        self.assertEqual(models["heavy"]["name"], "heavy - driver")
        self.assertEqual(models["local-sub"]["name"], "local-sub - this GPU")

    def test_the_provider_name_tracks_the_host(self):
        # DERIVED from --host, so unlike a lane label it is regenerated: one
        # carried over would label the picker with a box the baseURL no longer
        # points at.
        with open(self.cfg, "w") as f:
            json.dump({**self.USER_CONFIG,
                       "provider": {"ferry": {"name": "Ferry (some-other-box)"}}}, f)
        self.run_ferry()
        self.assertEqual(self.read()["provider"]["ferry"]["name"], "Ferry (127.0.0.1)")

    def test_permission_is_the_bare_allow_enum_when_the_config_has_none(self):
        # opencode's schema: PermissionConfig is anyOf[PermissionActionConfig,
        # {read,edit,bash,...}], and PermissionActionConfig is the bare enum.
        os.remove(self.cfg)
        out = self.run_ferry()
        self.assertEqual(self.read()["permission"], "allow")
        self.assertIn("permission=allow", out)

    def test_an_existing_permission_stays(self):
        for value in ({"bash": "ask", "edit": "ask"}, "deny", "ask"):
            with self.subTest(permission=value):
                with open(self.cfg, "w") as f:
                    json.dump({**self.USER_CONFIG, "permission": value}, f)
                out = self.run_ferry()
                self.assertEqual(self.read()["permission"], value)
                self.assertNotIn("permission=allow", out)

    def test_model_and_small_model_are_lane_names(self):
        self.run_ferry()
        cfg = self.read()
        self.assertEqual(cfg["model"], "ferry/heavy")
        # small_model follows the HOUSEKEEPER. opencode's schema calls it the
        # model "for tasks like title generation" — the housekeeping role, not
        # the fan-out one.
        self.assertEqual(cfg["small_model"], "ferry/super-flash")

    def test_agents_ferry_did_not_write_stay(self):
        self.run_ferry()
        agent = self.read()["agent"]
        self.assertEqual(set(agent),
                         BUILTIN_AGENTS | CUSTOM_AGENTS | {"my-custom-agent"})
        self.assertEqual(agent["my-custom-agent"],
                         self.USER_CONFIG["agent"]["my-custom-agent"])
        self.assertNotIn("scout", agent, "scout is ferry's own old pin")

    def test_stale_retired_lane_pin_is_gone(self):
        # The whole point: `compaction -> ferry/retired-vendor-model` resolved only
        # through a hidden back-compat alias. After a takeover, no key anywhere
        # in the file may name anything but the two lanes.
        self.run_ferry()
        blob = json.dumps(self.read())
        self.assertNotIn("retired-vendor-model", blob)

    def test_modern_host_uses_the_requested_agent_lane_defaults(self):
        self.run_ferry()
        agent = self.read()["agent"]
        for a in DRIVER_AGENTS:
            self.assertEqual(agent[a]["model"], "ferry/heavy")
        for a in LIGHT_AGENTS:
            self.assertEqual(agent[a]["model"], "ferry/flash")
        for a in STANDARD_AGENTS:
            self.assertEqual(agent[a]["model"], "ferry/medium")
        for a in EXPLORE_AGENTS:
            self.assertEqual(agent[a]["model"], "ferry/flash")
        for a in COMPACTION_AGENTS + HOUSE_AGENTS:
            self.assertEqual(agent[a]["model"], "ferry/super-flash")

    def test_the_builtin_general_worker_is_disabled_not_deleted(self):
        # Deleting the key does NOT remove the agent: opencode ships `general`
        # as a built-in, and an unpinned built-in reappears inheriting the
        # primary model — i.e. the expensive driver lane would run the fan-out.
        self.run_ferry()
        agent = self.read()["agent"]
        for a in DISABLED_AGENTS:
            self.assertEqual(agent[a], {"disable": True},
                             "general must be disabled, with no model key")

    def test_the_two_workers_are_subagents_carrying_the_band_descriptions(self):
        # The description is the ONLY thing the driver sees at dispatch time
        # (opencode's task tool has no model parameter), so the band rule has
        # to be in it verbatim.
        self.run_ferry()
        agent = self.read()["agent"]
        self.assertEqual(agent["light"], {"description": LIGHT_DESC,
                                          "mode": "subagent",
                                          "model": "ferry/flash"})
        self.assertEqual(agent["standard"], {"description": STANDARD_DESC,
                                             "mode": "subagent",
                                             "model": "ferry/medium"})

    def test_no_default_leaves_the_takeover_keys_alone(self):
        self.run_ferry("--no-default")
        cfg = self.read()
        self.assertEqual(cfg["permission"], self.USER_CONFIG["permission"])
        self.assertEqual(cfg["model"], self.USER_CONFIG["model"])
        self.assertIn("my-custom-agent", cfg["agent"])
        self.assertIn("ferry", cfg["provider"])   # provider is still wired


class TestKeepsWhatFerryDidNotWrite(FerryOpencodeCase):
    """Issue #9: an update may touch ferry's own agent entries and nothing else.

    There is no record of what ferry wrote, so old installs work the same as new
    ones: ferry recognises its entries by value, on the agent names it manages.
    """

    RULES = {"bash": {"*": "allow", "rm *": "deny"}}

    def setUp(self):
        super().setUp()
        # A bound-then-closed port: connection refused, deterministically.
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.dead_port = s.getsockname()[1]
        s.close()

    def wire(self, agent, **extra):
        with open(self.cfg, "w") as f:
            json.dump({"agent": agent, **extra}, f)

    def agents_after(self, agent, *args, **kw):
        self.wire(agent)
        self.out = self.run_ferry(*args, **kw)
        return self.read()["agent"]

    def test_rules_added_to_ferrys_agents_survive_and_the_pins_update(self):
        names = ("build", "plan", "explore", "compaction", "title", "summary",
                 "light", "standard")
        agent = self.agents_after(
            {n: {"model": "ferry/retired-lane", "permission": self.RULES,
                 "temperature": 0.1} for n in names})
        for n in names:
            with self.subTest(agent=n):
                self.assertEqual(agent[n]["permission"], self.RULES)
                self.assertEqual(agent[n]["temperature"], 0.1)
                self.assertIn(agent[n]["model"], {"ferry/heavy", "ferry/medium",
                                                  "ferry/flash", "ferry/super-flash"})
        self.assertEqual(agent["light"]["description"], LIGHT_DESC)
        self.assertEqual(agent["standard"]["mode"], "subagent")

    def test_rules_with_no_model_get_the_pin_added(self):
        agent = self.agents_after({"build": {"permission": self.RULES},
                                   "light": {"permission": self.RULES}})
        self.assertEqual(agent["build"],
                         {"permission": self.RULES, "model": "ferry/heavy"})
        self.assertEqual(agent["light"],
                         {"permission": self.RULES, "description": LIGHT_DESC,
                          "mode": "subagent", "model": "ferry/flash"})

    def test_a_model_from_another_provider_stays(self):
        mine = {"plan": {"model": "other/big"},
                "light": {"model": "other/small", "mode": "primary",
                          "description": "mine"},
                "general": {"model": "other/mid"}}
        agent = self.agents_after(mine)
        for n, spec in mine.items():
            self.assertEqual(agent[n], spec)
        self.assertEqual(agent["build"]["model"], "ferry/heavy")
        self.assertIn("Agents kept", self.out)
        self.assertNotIn("build/plan -> ferry/heavy", self.out)

    def test_someone_elses_agent_that_shares_a_ferry_name_stays(self):
        mine = {"standard": {"description": "house style checker", "prompt": "p"}}
        self.assertEqual(self.agents_after(mine)["standard"], mine["standard"])

    def test_a_rewritten_description_stays_on_a_ferry_pin(self):
        agent = self.agents_after({"light": {"model": "ferry/retired-lane",
                                             "mode": "subagent",
                                             "description": "my own band"}})
        self.assertEqual(agent["light"], {"model": "ferry/flash",
                                          "mode": "subagent",
                                          "description": "my own band"})

    def test_an_older_ferry_description_updates(self):
        agent = self.agents_after({"light": {
            "model": "ferry/flash", "mode": "subagent",
            "description": "Worker for tasks rated 0-40 of 100 complexity: old text"}})
        self.assertEqual(agent["light"]["description"], LIGHT_DESC)

    def test_general(self):
        cases = [
            ("old ferry pin", {"model": "ferry/flash"}, {"disable": True}),
            ("old pin plus rules", {"model": "ferry/flash", "permission": self.RULES},
             {"permission": self.RULES, "disable": True}),
            ("rules only", {"permission": self.RULES},
             {"permission": self.RULES, "disable": True}),
            ("turned back on", {"disable": False}, {"disable": False}),
            ("own prompt", {"prompt": "p"}, {"prompt": "p"}),
        ]
        for label, before, after in cases:
            with self.subTest(label):
                self.assertEqual(self.agents_after({"general": before})["general"], after)

    def test_scout_goes_only_when_it_is_ferrys_bare_pin(self):
        self.assertNotIn("scout", self.agents_after({"scout": {"model": "ferry/flash"}}))
        mine = {"model": "ferry/flash", "prompt": "look around"}
        self.assertEqual(self.agents_after({"scout": mine})["scout"], mine)

    def test_unreadable_lane_list_leaves_standard_as_it_is(self):
        mine = {"description": STANDARD_DESC, "mode": "subagent",
                "model": "ferry/medium", "permission": self.RULES}
        agent = self.agents_after({"standard": mine}, port=self.dead_port)
        self.assertIn("Could not query", self.out)
        self.assertEqual(agent["standard"], mine)
        self.assertNotIn("standard -> ferry/flash", self.out)
        self.assertNotIn("flash (standard)", self.out)
        self.assertIn("standard stays on ferry/medium", self.out)
        self.assertIn("medium", self.read()["provider"]["ferry"]["models"],
                      "a kept pin must still name a declared lane")

    def test_a_readable_list_without_medium_still_moves_standard(self):
        # The control: the host answered, and it has no medium.
        old = [lane for lane in CATALOGUE if lane != "medium"]
        with mock.patch(__name__ + ".CATALOGUE", old):
            agent = self.agents_after({"standard": {"model": "ferry/medium"}})
        self.assertEqual(agent["standard"]["model"], "ferry/flash")

    def test_an_explicit_lane_still_applies_when_the_list_is_unreadable(self):
        agent = self.agents_after({"standard": {"model": "ferry/medium"}},
                                  "--super", port=self.dead_port)
        self.assertEqual(agent["standard"]["model"], "ferry/super-flash")

    def test_a_second_run_changes_nothing(self):
        self.wire({"build": {"permission": self.RULES}, "tool-a": {"prompt": "x"}},
                  permission={"bash": "ask"})
        self.run_ferry()
        first = self.read()
        self.run_ferry()
        self.assertEqual(self.read(), first)


class TestLaneNamesOnly(FerryOpencodeCase):
    """The served catalogue validates the pair; it never populates the config."""

    def test_role_lanes_and_selectable_medium_are_declared(self):
        self.run_ferry()
        models = self.read()["provider"]["ferry"]["models"]
        self.assertEqual(set(models), {"heavy", "medium", "flash", "super-flash"})

    def test_old_catalogue_does_not_advertise_medium_unless_explicitly_selected(self):
        old_catalogue = [lane for lane in CATALOGUE if lane != "medium"]
        with mock.patch(__name__ + ".CATALOGUE", old_catalogue):
            self.run_ferry()
            self.assertNotIn("medium", self.read()["provider"]["ferry"]["models"])

            self.run_ferry("--model", "medium")
            self.assertIn("medium", self.read()["provider"]["ferry"]["models"])

    def test_old_catalogue_keeps_standard_fallback_and_compaction_house_lane(self):
        old_catalogue = [lane for lane in CATALOGUE if lane != "medium"]
        with mock.patch(__name__ + ".CATALOGUE", old_catalogue):
            self.run_ferry()
        cfg = self.read()
        self.assertNotIn("medium", cfg["provider"]["ferry"]["models"])
        # No medium on the wire => standard falls back onto flash rather than
        # naming a lane this host cannot resolve.
        self.assertEqual(cfg["agent"]["standard"]["model"], "ferry/flash")
        self.assertEqual(cfg["agent"]["light"]["model"], "ferry/flash")
        self.assertEqual(cfg["agent"]["explore"]["model"], "ferry/flash")
        self.assertEqual(cfg["agent"]["compaction"]["model"], "ferry/super-flash")
        self.assertEqual(cfg["agent"]["general"], {"disable": True})

    def test_catalogue_omission_of_the_title_summary_lane_does_not_warn(self):
        # A compatible host can omit the title/summary lane from /v1/models.
        # It must still generate a valid config without a false warning.
        out = self.run_ferry()
        self.assertNotIn("does not serve", out)

    def test_fallback_deployments_never_reach_the_config(self):
        self.run_ferry()
        blob = json.dumps(self.read())
        for lane in ("flash-fallback-1", "flash-fallback-2", "flash-fallback-3",
                     "orch-fallback-1", "orch-fallback-2", "orch-fallback-3"):
            self.assertNotIn(lane, blob, f"{lane} is router-only, not client-selectable")

    def test_local_pair_carries_the_kv_limits(self):
        # The local lanes cap KV at 131072, so opencode's 32k output reservation
        # has to be pulled down to 8k or a ~100k prompt returns a clean 400.
        self.run_ferry("--local")
        cfg = self.read()
        models = cfg["provider"]["ferry"]["models"]
        # No third GPU lane exists, so the housekeeper shares the worker — and
        # the models map must not end up with a duplicate entry for it.
        self.assertEqual(set(models), {"local-orch", "local-sub"})
        for lane in models.values():
            self.assertEqual(lane["limit"], {"context": 131072, "output": 8192})
            # The mlx servers behind the GPU pair take no image input, so the
            # pair must NOT advertise one: opencode would ship the bytes.
            self.assertNotIn("modalities", lane)
        self.assertEqual(cfg["model"], "ferry/local-orch")
        self.assertEqual(cfg["small_model"], "ferry/local-sub")
        for a in NON_DRIVER_AGENTS:
            self.assertEqual(cfg["agent"][a]["model"], "ferry/local-sub")
        # Two lanes only, so light and standard collapse onto the same one —
        # they stay two AGENTS (the band split is about which one the driver
        # picks), and general is disabled here exactly as it is on cloud.
        self.assertEqual(cfg["agent"]["light"]["mode"], "subagent")
        self.assertEqual(cfg["agent"]["standard"]["mode"], "subagent")
        self.assertEqual(cfg["agent"]["general"], {"disable": True})

    def test_an_explicit_small_model_overrides_every_worker_lane(self):
        # --small-model is one knob for the whole fan-out: the band split says
        # which worker the driver picks, not which lanes stay alive when the
        # operator has named one.
        self.run_ferry("--small-model", "medium")
        cfg = self.read()
        for a in WORKER_AGENTS:
            self.assertEqual(cfg["agent"][a]["model"], "ferry/medium")
        # The driver and the housekeeping lanes are untouched by it.
        self.assertEqual(cfg["model"], "ferry/heavy")
        for a in COMPACTION_AGENTS + HOUSE_AGENTS:
            self.assertEqual(cfg["agent"][a]["model"], "ferry/super-flash")

    def test_unserved_lane_warns_instead_of_silently_wiring(self):
        out = self.run_ferry("--model", "no-such-lane")
        self.assertIn("does not serve", out)
        self.assertIn("no-such-lane", out)

    def test_cloud_role_lanes_declare_image_and_pdf_input(self):
        # opencode gates attachments on `modalities.input`: a custom-provider
        # lane without it has capabilities.input.image == false, and opencode
        # then swaps a pasted screenshot for the text `ERROR: Cannot read
        # "x.png" (this model does not support image input). Inform the user.`
        # before the request ever reaches the front. The cloud role lanes read
        # images and PDFs (probed 2026-09-05), so each must say so. `medium`
        # deliberately has no modality declaration: its international GLM-5.3
        # backend is text-only, and a static client config cannot safely vary
        # that declaration with a fleet selected per request.
        self.run_ferry()
        models = self.read()["provider"]["ferry"]["models"]
        for lane in ("heavy", "flash", "super-flash"):
            self.assertEqual(models[lane]["modalities"],
                             {"input": ["text", "image", "pdf"],
                              "output": ["text"]}, lane)
        self.assertNotIn("modalities", models["medium"])

    def test_cloud_lanes_carry_the_200k_compaction_limit(self):
        # opencode's overflow check never fires when limit.context is 0 (what a
        # model with no limit resolves to), so every cloud lane, medium
        # included, declares 208000 (minus compaction.reserved 8000 = 200k).
        # output must be present (opencode rejects a limit without it) and 0
        # (what it already resolves to). medium still has no modalities.
        self.run_ferry()
        models = self.read()["provider"]["ferry"]["models"]
        want = {"context": 208000, "input": 208000, "output": 0}
        for lane in ("heavy", "flash", "super-flash", "medium"):
            self.assertEqual(models[lane]["limit"], want, lane)
        self.assertNotIn("modalities", models["medium"])
        # The local pair keeps its own, smaller limit.
        self.run_ferry("--local")
        for lane, spec in self.read()["provider"]["ferry"]["models"].items():
            if lane in ("local-orch", "local-sub"):
                self.assertEqual(spec["limit"],
                                 {"context": 131072, "output": 8192}, lane)

    def test_a_rerun_adds_modalities_to_a_config_written_before_them(self):
        # Every client config generated before this declaration existed has
        # the lane entries without it. The spec is rebuilt per lane on each
        # run (only a hand-written `name` survives), so a plain re-run must
        # upgrade the old shape rather than preserve it.
        with open(self.cfg, "w") as f:
            json.dump({"provider": {"ferry": {"models": {
                "heavy": {"name": "heavy - driver"},
                "flash": {"name": "flash"},
                "super-flash": {"name": "super-flash"},
            }}}}, f)
        self.run_ferry()
        models = self.read()["provider"]["ferry"]["models"]
        self.assertEqual(models["heavy"]["name"], "heavy - driver")
        self.assertIn("image", models["heavy"]["modalities"]["input"])
        self.assertIn("image", models["flash"]["modalities"]["input"])


class TestMasterKeyAuth(FerryOpencodeCase):
    """v1.22.0 — the front door can sit behind a litellm master_key.

    client.json gains an optional `master_key`; when it is set (or --key is
    passed) the generated provider carries it as the bearer AND the catalogue
    check sends it, because an authed door 401s a bare /v1/models and that
    would read as "host down" and wire the lanes unchecked. When absent, the
    legacy 'local' token is written and no Authorization header is sent, so a
    keyless LAN setup is byte-for-byte unchanged.
    """

    PROFILE_KEY = "sk-test-ferry-master"

    def client_home(self, master_key=None):
        home = tempfile.mkdtemp(prefix="ferry-oc-home-")
        self.addCleanup(shutil.rmtree, home, True)
        fdir = os.path.join(home, ".config", "ferry")
        os.makedirs(fdir)
        prof = {"host": "127.0.0.1", "port": str(self.port)}
        if master_key is not None:
            prof["master_key"] = master_key
        with open(os.path.join(fdir, "client.json"), "w") as f:
            json.dump(prof, f)
        return home

    def setUp(self):
        super().setUp()
        _ModelsHandler.LAST_AUTH = None

    def test_profile_master_key_reaches_the_generated_config(self):
        home = self.client_home(self.PROFILE_KEY)
        self.run_ferry(home=home)
        opts = self.read()["provider"]["ferry"]["options"]
        self.assertEqual(opts["apiKey"], self.PROFILE_KEY)

    def test_without_a_key_the_legacy_local_token_is_kept(self):
        home = self.client_home()
        self.run_ferry(home=home)
        self.assertEqual(self.read()["provider"]["ferry"]["options"]["apiKey"], "local")

    def test_the_key_flag_overrides_the_profile(self):
        home = self.client_home(self.PROFILE_KEY)
        self.run_ferry("--key", "sk-flag-key", home=home)
        self.assertEqual(self.read()["provider"]["ferry"]["options"]["apiKey"],
                         "sk-flag-key")

    def test_the_catalogue_check_authenticates_with_the_profile_key(self):
        home = self.client_home(self.PROFILE_KEY)
        self.run_ferry(home=home)
        self.assertEqual(_ModelsHandler.LAST_AUTH, f"Bearer {self.PROFILE_KEY}",
                         "an authed door 401s a bare catalogue check")

    def test_the_catalogue_check_prefers_the_flag_key(self):
        home = self.client_home(self.PROFILE_KEY)
        self.run_ferry("--key", "sk-flag-key", home=home)
        self.assertEqual(_ModelsHandler.LAST_AUTH, "Bearer sk-flag-key")

    def test_no_key_sends_no_authorization_header(self):
        home = self.client_home()
        self.run_ferry(home=home)
        self.assertIsNone(_ModelsHandler.LAST_AUTH,
                          "a keyless LAN setup must request the catalogue bare")

    def test_the_key_is_never_printed(self):
        home = self.client_home(self.PROFILE_KEY)
        out = self.run_ferry(home=home)
        self.assertNotIn(self.PROFILE_KEY, out)


class TestSuperProfile(FerryOpencodeCase):
    """`--super` — the cheap cloud profile: heavy drives, super-flash everywhere.

    Every non-driver agent collapses onto super-flash (light/standard/explore/
    title/summary/compaction and small_model), while build/plan and the model
    stay on heavy. A later explicit flag must still win over the profile.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        # A bound-then-closed port: connection refused, deterministically, which
        # is the "wires unchecked" path — the config must land anyway.
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        cls.dead_port = s.getsockname()[1]
        s.close()

    def test_super_wires_the_full_pin_set_with_the_host_unreachable(self):
        out = self.run_ferry("--super", port=self.dead_port)
        self.assertIn("Could not query", out,
                      "the host was supposed to be unreachable")
        cfg = self.read()
        self.assertEqual(cfg["model"], "ferry/heavy")
        self.assertEqual(cfg["small_model"], "ferry/super-flash")
        agent = cfg["agent"]
        for a in DRIVER_AGENTS:
            self.assertEqual(agent[a]["model"], "ferry/heavy")
        for a in NON_DRIVER_AGENTS:
            self.assertEqual(agent[a]["model"], "ferry/super-flash")
        self.assertEqual(agent["general"], {"disable": True})

    def test_unreachable_catalogue_keeps_standard_fallback_and_compaction_house_lane(self):
        out = self.run_ferry(port=self.dead_port)
        self.assertIn("Could not query", out,
                      "the host was supposed to be unreachable")
        cfg = self.read()
        self.assertNotIn("medium", cfg["provider"]["ferry"]["models"])
        self.assertEqual(cfg["agent"]["standard"]["model"], "ferry/flash")
        self.assertEqual(cfg["agent"]["light"]["model"], "ferry/flash")
        self.assertEqual(cfg["agent"]["explore"]["model"], "ferry/flash")
        self.assertEqual(cfg["agent"]["compaction"]["model"], "ferry/super-flash")
        self.assertEqual(cfg["agent"]["general"], {"disable": True})

    def test_a_later_explicit_small_model_flag_wins_over_super(self):
        self.run_ferry("--super", "--small-model", "flash")
        agent = self.read()["agent"]
        for a in WORKER_AGENTS:
            self.assertEqual(agent[a]["model"], "ferry/flash")
        for a in COMPACTION_AGENTS + HOUSE_AGENTS:
            self.assertEqual(agent[a]["model"], "ferry/super-flash")
        cfg = self.read()
        self.assertEqual(cfg["model"], "ferry/heavy")
        # small_model follows the housekeeper, which --super pinned and the
        # later flag did not touch.
        self.assertEqual(cfg["small_model"], "ferry/super-flash")

    def test_a_later_explicit_housekeeper_flag_wins_over_super(self):
        self.run_ferry("--super", "--housekeeper", "flash")
        cfg = self.read()
        for a in WORKER_AGENTS:
            self.assertEqual(cfg["agent"][a]["model"], "ferry/super-flash")
        for a in COMPACTION_AGENTS + HOUSE_AGENTS:
            self.assertEqual(cfg["agent"][a]["model"], "ferry/flash")
        self.assertEqual(cfg["small_model"], "ferry/flash")

    def test_super_tolerates_catalogue_omission_of_its_shared_lane(self):
        # The stub catalogue omits super-flash. Under --super it is shared by
        # every non-driver agent, so its omission must not cause a false warning.
        out = self.run_ferry("--super")
        self.assertNotIn("does not serve", out)


class TestGoalPlugin(FerryOpencodeCase):
    # The entry ferry writes is the NAME-PREFIXED TARBALL form, and nothing
    # else. On opencode 1.18.29 a bare `github:`/URL spec has no npm name, so
    # `npa(pkg).name ?? pkg` yields the raw spec and Npm.add throws AFTER a
    # successful reify (packages/core/src/npm.ts:117-134) — the package is on
    # disk and the plugin never loads, with nothing logged. Any GIT spec whose
    # package.json declares build/prepack additionally dies in pacote's prepare
    # step inside the bun binary. The ref is still pinned because the spec
    # string IS opencode's cache key. Bump alongside GOAL_PLUGIN_REF.
    REF = "v1.5.3"
    VERSION = "1.5.3"
    PKG = "opencode-goal-pro-max-complete-plugin"
    BASE = "github:sblattj/opencode-goal-pro-max-complete-plugin"
    TARBALL = (f"https://github.com/sblattj/opencode-goal-pro-max-complete-plugin"
               f"/archive/refs/tags/{REF}.tar.gz")
    PLUGIN = f"{PKG}@{TARBALL}"
    # The plugin's FIRST home, through v0.11.0. That repo is gone (404), so the
    # canonical spec every earlier ferry wrote is now an uninstallable entry -
    # these spellings are historical and must keep being RECOGNISED, never
    # written. The legacy-spelling tests below build from these on purpose.
    OLD_PKG = "opencode-goal-plugin"
    OLD_BASE = "github:sblattj/OpenCode-goal-plugin"
    OLD_PLUGIN = (f"{OLD_PKG}@https://github.com/sblattj/OpenCode-goal-plugin"
                  f"/archive/refs/tags/v0.11.0.tar.gz")
    GOAL_COMMAND = {
        "description": "Set a session-scoped goal and auto-continue until complete.",
        "template": "$ARGUMENTS",
        "agent": "build",
    }

    def test_appended_when_absent(self):
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_user_plugins_are_preserved_and_ordered_first(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": ["some-other-plugin"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], ["some-other-plugin", self.PLUGIN])

    def test_not_duplicated_on_a_second_run(self):
        self.run_ferry()
        self.run_ferry()
        self.assertEqual(self.read()["plugin"].count(self.PLUGIN), 1)

    def test_a_pin_to_the_current_ref_is_left_alone(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.PLUGIN]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_an_unpinned_entry_is_rewritten_to_the_pinned_spec(self):
        """opencode keys its package cache on the spec STRING and never
        refreshes a cached git plugin, so an unpinned entry pins a machine to
        whatever commit it first fetched. Rewriting it is the rollout."""
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.OLD_BASE]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_an_older_pin_is_rewritten_to_the_current_ref(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [f"{self.OLD_BASE}#v0.9.0"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_an_unpinned_tuple_entry_is_repinned_and_keeps_its_options(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [[self.OLD_BASE, {"enabled": True}]]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [[self.PLUGIN, {"enabled": True}]])

    def test_repinning_is_idempotent_on_a_second_run(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.OLD_BASE]}, f)
        self.run_ferry()
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_the_pkg_plus_options_tuple_form_counts_as_present(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [[self.PLUGIN, {"enabled": True}]]}, f)
        self.run_ferry()
        self.assertEqual(len(self.read()["plugin"]), 1)

    # ── the plugin's /goal slash command (opencode's top-level `command`) ──
    def test_goal_command_is_added_when_command_is_absent(self):
        self.run_ferry()
        self.assertEqual(self.read()["command"]["goal"], self.GOAL_COMMAND)

    def test_an_unrelated_command_is_preserved(self):
        mine = {"description": "mine", "template": "hi"}
        with open(self.cfg, "w") as f:
            json.dump({"command": {"mine": mine}}, f)
        self.run_ferry()
        cmds = self.read()["command"]
        self.assertEqual(cmds["mine"], mine)
        self.assertEqual(cmds["goal"], self.GOAL_COMMAND)

    def test_a_customised_goal_command_is_left_unchanged(self):
        custom = {"description": "my own goal", "template": "$ARGUMENTS", "agent": "plan"}
        with open(self.cfg, "w") as f:
            json.dump({"command": {"goal": custom}}, f)
        self.run_ferry()
        self.assertEqual(self.read()["command"]["goal"], custom)

    def test_the_goal_command_is_a_no_op_on_a_second_run(self):
        self.run_ferry()
        self.run_ferry()
        self.assertEqual(self.read()["command"], {"goal": self.GOAL_COMMAND})

    def test_legacy_prevalentware_plugin_is_migrated_to_new_plugin(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": ["@prevalentware/opencode-goal-plugin"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_legacy_bare_opencode_goal_plugin_is_migrated(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": ["opencode-goal-plugin"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_legacy_willytop8_plugin_is_migrated(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": ["github:willytop8/OpenCode-goal-plugin"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_legacy_version_pinned_entry_is_migrated(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": ["@prevalentware/opencode-goal-plugin@0.1.30"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_legacy_tuple_entry_is_migrated(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [["@prevalentware/opencode-goal-plugin", {"enabled": True}]]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [[self.PLUGIN, {"enabled": True}]])

    def test_deduplicates_legacy_and_new_entries(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": ["opencode-goal-plugin", self.PLUGIN]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    # ── a LOCAL fork of the same plugin ───────────────────────────────────
    LOCAL_FORK = "/Users/someone/code/opencode-goal-plugin/dist/server.js"

    def test_a_local_path_to_the_same_plugin_counts_as_present(self):
        """opencode also accepts a filesystem path, and Bun cannot resolve a
        PRIVATE repo over `github:` - so a hard fork of this plugin can only be
        named by path. Matching the npm name alone re-appended upstream on every
        run, and opencode then loaded the fork AND the broken package the fork
        exists to replace. Found live in this host's own config, 2026-08-30."""
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.LOCAL_FORK]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.LOCAL_FORK])

    def test_a_near_miss_path_still_gets_the_plugin(self):
        """Control. If a path that merely RESEMBLES the plugin also counted as
        present, the assertion above would pass by matching everything, and
        ferry would quietly stop installing its own plugin."""
        near = "/Users/someone/code/opencode-goal-plugin-extras/dist/server.js"
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [near]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [near, self.PLUGIN])

    def test_a_single_file_named_for_the_plugin_counts_as_present(self):
        entry = "/Users/someone/plugins/opencode-goal-plugin.js"
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [entry]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [entry])

    def test_a_local_fork_in_the_tuple_form_counts_as_present(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [[self.LOCAL_FORK, {"enabled": True}]]}, f)
        self.run_ferry()
        self.assertEqual(len(self.read()["plugin"]), 1)

    def test_the_status_line_reports_what_actually_satisfies_the_check(self):
        """It printed GOAL_PLUGIN unconditionally, so a run that appended nothing
        still read as 'installed opencode-goal-plugin' - the operator's only
        on-screen evidence, and it disagreed with the file."""
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.LOCAL_FORK]}, f)
        out = self.run_ferry()
        self.assertIn(self.LOCAL_FORK, out)
        self.assertIn("upstream not added", out)

    def test_the_status_line_names_the_package_when_it_does_install_it(self):
        """Control for the pair above: on a config with no plugin at all the
        line must still name what ferry added, or the assertion above could pass
        by the line never mentioning the package under any circumstances."""
        out = self.run_ferry()
        self.assertIn(self.PLUGIN, out)
        self.assertNotIn("upstream not added", out)

    # ── v1.30.1: every spelling ferry ever wrote is an UNLOADABLE spec ─────
    # Each of these installed to disk on opencode 1.18.29 and was then silently
    # discarded, so a machine carrying one has never once run the plugin.
    def test_the_v1294_bare_github_pin_is_migrated(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [f"{self.OLD_BASE}#v0.9.1"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_a_name_prefixed_git_spec_is_migrated(self):
        """Name-prefixed fixes the npa defect but NOT the pacote prepare defect:
        the plugin has declared build+prepack since v0.9.1, so a git spec still
        dies with `git dep preparation failed`. Only the tarball is immune."""
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [f"{self.OLD_PKG}@{self.OLD_BASE}#v0.9.0"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_an_older_tarball_url_is_migrated(self):
        old = ("https://github.com/sblattj/OpenCode-goal-plugin"
               "/archive/refs/tags/v0.9.1.tar.gz")
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [old]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_an_older_named_tarball_is_migrated(self):
        old = f"{self.OLD_PKG}@https://github.com/sblattj/OpenCode-goal-plugin/archive/refs/tags/v0.10.0.tar.gz"
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [old]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_a_git_plus_https_url_is_migrated(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [
                "git+https://github.com/sblattj/OpenCode-goal-plugin.git#v0.9.0"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_a_willytop8_tarball_is_migrated(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [
                "https://github.com/willytop8/opencode-goal-plugin/archive/refs/tags/v0.8.2.tar.gz"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_a_bare_github_tuple_is_migrated_and_keeps_its_options(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [[f"{self.OLD_BASE}#v0.9.1", {"enabled": True}]]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [[self.PLUGIN, {"enabled": True}]])

    def test_a_tarball_tuple_is_migrated_and_keeps_its_options(self):
        old = f"{self.OLD_PKG}@https://github.com/sblattj/OpenCode-goal-plugin/archive/refs/tags/v0.10.0.tar.gz"
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [[old, {"enabled": False}]]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [[self.PLUGIN, {"enabled": False}]])

    def test_every_dead_spelling_at_once_collapses_to_one_entry(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [
                "some-other-plugin",
                f"{self.OLD_BASE}#v0.9.1",
                f"{self.OLD_PKG}@{self.OLD_BASE}#v0.9.0",
                "https://github.com/sblattj/OpenCode-goal-plugin/archive/refs/tags/v0.9.1.tar.gz",
                "@prevalentware/opencode-goal-plugin",
            ]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], ["some-other-plugin", self.PLUGIN])

    def test_an_unrelated_plugin_naming_another_owner_is_untouched(self):
        """Control for the repo-substring rule: it must key on OUR repo, not on
        the words `opencode` and `plugin` appearing near each other."""
        other = "github:someoneelse/opencode-tidy-plugin#v1.0.0"
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [other]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [other, self.PLUGIN])

    def test_a_local_path_naming_our_repo_is_still_left_alone(self):
        """A fork checked out under a `sblattj/OpenCode-goal-plugin` directory
        matches the repo substring, and must STILL not be rewritten - a path is
        the only way to name a private fork."""
        fork = "/Users/someone/code/sblattj/OpenCode-goal-plugin/dist/server.js"
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [fork]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [fork])

    # ── the plugin moved: sblattj/OpenCode-goal-plugin (404) -> pro-max ─────
    # The pro-max plugin's own installer writes a file:// entry for its local
    # install. A remote spec next to it would load the plugin twice (or, for the
    # dead v0.11.0 spec, fail silently on every start), so a LOCAL install that
    # satisfies the plugin now means ferry writes NO remote spec at all.
    USER_INSTALL = "file:///Users/someone/.local/share/opencode-goal-pro-max-complete-plugin"

    def seed_cache(self, spec, pkg):
        d = os.path.normpath(os.path.join(self.packages_root(), spec))
        os.makedirs(os.path.join(d, "node_modules", pkg), exist_ok=True)
        with open(os.path.join(d, "node_modules", pkg, "package.json"), "w") as f:
            json.dump({"name": pkg, "version": "0.11.0"}, f)
        return d

    def test_a_user_install_replaces_the_dead_spec_and_its_cache_is_purged(self):
        """Case (a): the live config on the host that found this - the pro-max
        installer's file:// entry plus ferry's dead v0.11.0 spec. The spec goes
        (it is in migrated_from, so its cache directory is purged) and nothing
        remote is written back."""
        dead = self.seed_cache(self.OLD_PLUGIN, self.OLD_PKG)
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.USER_INSTALL, self.OLD_PLUGIN]}, f)
        out = self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.USER_INSTALL])
        self.assertFalse(os.path.exists(dead), out)
        self.assertIn("Cache purged", out)
        self.assertIn("provided by " + self.USER_INSTALL, out)

    def test_a_user_install_also_drops_the_current_canonical_spec(self):
        """Not just dead spellings: the user's install satisfies the plugin, so
        even the spec this ferry would write is removed."""
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.PLUGIN, "some-other-plugin", self.USER_INSTALL]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], ["some-other-plugin", self.USER_INSTALL])

    def test_an_empty_plugin_list_gets_the_new_canonical_spec(self):
        """Case (b), spelled out against the literal new spec."""
        with open(self.cfg, "w") as f:
            json.dump({"plugin": []}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [
            "opencode-goal-pro-max-complete-plugin@https://github.com/sblattj/"
            "opencode-goal-pro-max-complete-plugin/archive/refs/tags/v1.5.3.tar.gz"])

    def test_the_old_repos_dead_v0110_spec_is_migrated_to_the_new_one(self):
        """Case (c): every machine ferry v1.43.0 or earlier wired."""
        dead = self.seed_cache(self.OLD_PLUGIN, self.OLD_PKG)
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.OLD_PLUGIN]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])
        self.assertFalse(os.path.exists(dead))

    def test_the_new_repos_github_spelling_is_migrated_too(self):
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [f"{self.BASE}#v1.0.0"]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.PLUGIN])

    def test_a_dev_checkout_of_the_new_plugin_counts_as_present(self):
        dev = "/Users/someone/code/opencode-goal-pro-max-complete-plugin/dist/goal-plugin.js"
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.OLD_PLUGIN, dev]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [dev])

    def test_a_neighbouring_new_name_directory_does_not_count(self):
        """Case (e), the control for the two above: a directory that merely
        STARTS with the new package name is not the plugin."""
        near = "/x/opencode-goal-pro-max-complete-plugin-extras/"
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [near]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [near, self.PLUGIN])

    def test_an_old_name_dev_path_still_satisfies_and_drops_the_spec(self):
        """Case (f): a checkout under the OLD directory name is still the goal
        plugin, so it satisfies the requirement - and, being a local install,
        it now pushes the remote spec out instead of sitting beside it."""
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.LOCAL_FORK, self.OLD_PLUGIN]}, f)
        self.run_ferry()
        self.assertEqual(self.read()["plugin"], [self.LOCAL_FORK])


class TestGoalPluginTuiConfig(FerryOpencodeCase):
    """The TUI half of the plugin is read from tui.json and NOWHERE else.

    opencode.json's `plugin` array feeds the SERVER plugin loader. A module
    loaded with kind:"tui" - the goal plugin's sidebar panel - comes from
    tui.json/tui.jsonc in the global config dir, $OPENCODE_TUI_CONFIG, a project
    tui file or a .opencode dir (packages/opencode/src/config/tui.ts:157-210).
    Listing the spec only in opencode.json loads the server half and, silently,
    nothing else.
    """

    PLUGIN = TestGoalPlugin.PLUGIN
    BASE = TestGoalPlugin.BASE

    def setUp(self):
        super().setUp()
        # The full-takeover target: ${XDG_CONFIG_HOME}/opencode/opencode.json.
        # Deliberately NOT created here: several cases below assert that this
        # directory never comes into existence, and a setUp that made it would
        # turn those into assertions about setUp.
        self.oc_dir = os.path.join(self.xdg_config, "opencode")
        self.global_cfg = os.path.join(self.oc_dir, "opencode.json")
        self.tui = os.path.join(self.oc_dir, "tui.json")

    def read_tui(self, path=None):
        with open(path or self.tui) as f:
            return json.load(f)

    def test_created_beside_the_global_config(self):
        out = self.run_ferry(config=self.global_cfg)
        self.assertEqual(self.read_tui(), {
            "$schema": "https://opencode.ai/tui.json",
            "plugin": [self.PLUGIN],
        })
        # Nothing is installed yet on this machine, so there is no colon-free
        # copy to point at: the spec goes in as the BOOTSTRAP form and the
        # status line says so. See TestGoalPluginTuiCopy for the install path.
        self.assertIn("tui.json: spec, TUI copy pending install", out)

    def test_merged_into_an_existing_tui_config_without_touching_other_keys(self):
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(self.tui, "w") as f:
            json.dump({"theme": "gruvbox", "plugin": ["their-tui-plugin"]}, f)
        self.run_ferry(config=self.global_cfg)
        data = self.read_tui()
        self.assertEqual(data["theme"], "gruvbox")
        self.assertEqual(data["plugin"], ["their-tui-plugin", self.PLUGIN])

    def test_a_dead_spec_in_tui_json_is_migrated_too(self):
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(self.tui, "w") as f:
            json.dump({"plugin": [f"{self.BASE}#v0.9.1"]}, f)
        self.run_ferry(config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [self.PLUGIN])

    def test_the_previous_tui_config_is_snapshotted(self):
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(self.tui, "w") as f:
            f.write('{\n  // a comment json.dump could never round-trip\n  "theme": "gruvbox"\n}\n')
        original = open(self.tui).read()
        self.run_ferry(config=self.global_cfg)
        snaps = [f for f in os.listdir(self.oc_dir)
                 if re.match(r"^tui\.\d{8}T\d{6}Z(-\d+)?\.jsonc$", f)]
        self.assertEqual(len(snaps), 1, os.listdir(self.oc_dir))
        with open(os.path.join(self.oc_dir, snaps[0])) as f:
            self.assertEqual(f.read(), original)

    def test_not_created_when_the_config_lives_elsewhere(self):
        """The ferry lane profiles (~/.config/ferry/opencode-*.json) and the
        --profiles-only / --no-opencode client scopes must never bring
        ~/.config/opencode into existence; that ABSENCE is what they mean."""
        elsewhere = os.path.join(self.dir, "ferry", "opencode-cloud.json")
        os.makedirs(os.path.dirname(elsewhere), exist_ok=True)
        out = self.run_ferry(config=elsewhere)
        self.assertFalse(os.path.exists(os.path.join(self.xdg_config, "opencode")),
                         "writing a profile created the global opencode dir")
        self.assertIn("tui.json: skipped", out)

    def test_no_tui_config_suppresses_it_on_the_global_target(self):
        out = self.run_ferry("--no-tui-config", config=self.global_cfg)
        self.assertFalse(os.path.exists(self.tui))
        self.assertIn("tui.json: skipped", out)

    def test_an_explicit_tui_config_is_honoured_from_anywhere(self):
        elsewhere = os.path.join(self.dir, "ferry", "opencode-cloud.json")
        os.makedirs(os.path.dirname(elsewhere), exist_ok=True)
        target = os.path.join(self.dir, "custom-tui.json")
        self.run_ferry("--tui-config", target, config=elsewhere)
        self.assertEqual(self.read_tui(target)["plugin"], [self.PLUGIN])
        self.assertFalse(os.path.exists(os.path.join(self.xdg_config, "opencode")))

    def test_no_default_never_writes_a_tui_config(self):
        out = self.run_ferry("--no-default", config=self.global_cfg)
        self.assertFalse(os.path.exists(self.tui))
        self.assertNotIn("tui.json", out)


class TestGoalPluginCacheHygiene(FerryOpencodeCase):
    """opencode NEVER invalidates ~/.cache/opencode/packages, so ferry must.

    The per-spec directory is path.join(cache, "packages", <raw spec>) with
    sanitize() a no-op off Windows, so the spec's slashes are PATH SEPARATORS
    (packages/core/src/npm.ts:43-47,79). With a name-prefixed spec the install
    short-circuits on the mere EXISTENCE of <dir>/node_modules/<name>
    (npm.ts:125-127), so an interrupted install is stuck forever.
    """

    PLUGIN = TestGoalPlugin.PLUGIN
    PKG = TestGoalPlugin.PKG
    BASE = TestGoalPlugin.BASE
    OLD_PKG = TestGoalPlugin.OLD_PKG

    # The exact directory opencode 1.18.29 creates for the canonical spec.
    # Node's path.join COLLAPSES the "//" after "https:"; python's os.path.join
    # does not, which is why the implementation runs it through normpath. This
    # literal is the observable: it was read off a real
    # `opencode plugin '<spec>' --global` run.
    CANONICAL_REL = os.path.join(
        "opencode-goal-pro-max-complete-plugin@https:", "github.com", "sblattj",
        "opencode-goal-pro-max-complete-plugin", "archive", "refs", "tags",
        f"{TestGoalPlugin.REF}.tar.gz")
    # Where every ferry up to v1.43.0 installed the plugin: the old repo's
    # v0.11.0 tarball. That repo is gone, so this directory is dead weight.
    OLD_CANONICAL_REL = os.path.join(
        "opencode-goal-plugin@https:", "github.com", "sblattj",
        "OpenCode-goal-plugin", "archive", "refs", "tags", "v0.11.0.tar.gz")

    def pkgdir(self, *parts):
        return os.path.join(self.packages_root(), *parts)

    def seed(self, rel, populated=False, pkg=None):
        # Directories under the OLD package name hold the OLD package: a
        # directory whose first component is `opencode-goal-plugin@...` was
        # installed by an old spec and carries node_modules/opencode-goal-plugin.
        if pkg is None:
            first = rel if isinstance(rel, str) else rel[0]
            pkg = self.PKG if first.startswith(self.PKG) else self.OLD_PKG
        d = self.pkgdir(rel) if isinstance(rel, str) else self.pkgdir(*rel)
        target = os.path.join(d, "node_modules", pkg)
        os.makedirs(os.path.join(target, "dist"), exist_ok=True)
        if populated:
            with open(os.path.join(target, "package.json"), "w") as f:
                json.dump({"name": pkg, "version": TestGoalPlugin.VERSION
                           if pkg == self.PKG else "0.11.0"}, f)
        return d

    def test_the_canonical_cache_path_is_the_node_normalised_one(self):
        """Guards the normpath: a populated canonical dir at THIS exact path is
        recognised as a real install and kept."""
        d = self.seed(self.CANONICAL_REL, populated=True)
        self.run_ferry()
        self.assertTrue(os.path.exists(os.path.join(d, "node_modules", self.PKG,
                                                    "package.json")),
                        "a good install was purged")

    def test_an_interrupted_canonical_install_is_removed(self):
        """Control for the case above, varying exactly one factor: the same
        directory WITHOUT package.json is the interrupted state that opencode's
        existence-only short-circuit treats as installed forever."""
        d = self.seed(self.CANONICAL_REL, populated=False)
        out = self.run_ferry()
        self.assertFalse(os.path.exists(d), "the empty install was kept")
        self.assertIn("Cache purged", out)

    def test_the_known_dead_directories_are_removed(self):
        dead = [
            os.path.join("github:sblattj", "OpenCode-goal-plugin#v0.9.1"),
            os.path.join("github:sblattj", "OpenCode-goal-plugin"),
            "opencode-goal-plugin@latest",
            # The old repo's last canonical spec, purged even when no config
            # names it any more (e.g. a user install replaced it by hand).
            self.OLD_CANONICAL_REL,
        ]
        made = [self.seed(d, populated=True) for d in dead]
        self.run_ferry()
        for d in made:
            self.assertFalse(os.path.exists(d), f"{d} survived")

    def test_an_unrelated_package_directory_is_untouched(self):
        """The safety rule: only paths carrying our package name may be deleted."""
        keep = self.seed("foo", populated=True)
        self.seed("opencode-goal-plugin@latest", populated=True)
        self.run_ferry()
        self.assertTrue(os.path.exists(keep), "an unrelated cache dir was deleted")

    def test_a_migrated_away_spec_loses_its_cache_directory(self):
        old_spec = f"{self.OLD_PKG}@https://github.com/sblattj/OpenCode-goal-plugin/archive/refs/tags/v0.10.0.tar.gz"
        d = self.seed(os.path.join(
            "opencode-goal-plugin@https:", "github.com", "sblattj",
            "OpenCode-goal-plugin", "archive", "refs", "tags",
            "v0.10.0.tar.gz"), populated=True)
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [old_spec]}, f)
        self.run_ferry()
        self.assertFalse(os.path.exists(d))

    def test_migrating_an_old_tarball_keeps_a_good_canonical_install(self):
        """Purging must delete the PER-SPEC directory, never the whole
        `opencode-goal-plugin@https:` subtree they share - that would destroy a
        working install while cleaning up a stale config entry, and an offline
        laptop would be left with nothing."""
        good = self.seed(self.CANONICAL_REL, populated=True)
        stale = self.seed(os.path.join(
            "opencode-goal-plugin@https:", "github.com", "sblattj",
            "OpenCode-goal-plugin", "archive", "refs", "tags",
            "v0.10.0.tar.gz"), populated=True)
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [
                f"{self.OLD_PKG}@https://github.com/sblattj/OpenCode-goal-plugin/archive/refs/tags/v0.10.0.tar.gz"]}, f)
        self.run_ferry()
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(os.path.join(good, "node_modules",
                                                    self.PKG, "package.json")))

    def test_keep_cache_leaves_everything_alone(self):
        d = self.seed("opencode-goal-plugin@latest", populated=True)
        out = self.run_ferry("--keep-cache")
        self.assertTrue(os.path.exists(d))
        self.assertNotIn("Cache purged", out)

    def test_no_default_never_purges(self):
        d = self.seed("opencode-goal-plugin@latest", populated=True)
        self.run_ferry("--no-default")
        self.assertTrue(os.path.exists(d))


# A stand-in for the real `opencode` binary. Records the argv and the
# environment it was handed, then either emulates a successful install into the
# package cache or fails the way opencode 1.18.29 fails on a git spec.
STUB_OPENCODE = '''#!/usr/bin/env python3
import json, os, sys

# Each major version rejects the other one's install command, as the real
# 1.19.0 and 2.2.5 do.
oc_version = os.environ.get("FERRY_TEST_STUB_OC_VERSION", "1.19.0")
v2 = oc_version.startswith("2")
if sys.argv[1:] == ["--version"]:
    with open(os.environ["FERRY_TEST_RECORD"] + ".version", "w") as f:
        json.dump({k: v for k, v in os.environ.items() if k.startswith("XDG_")}, f)
    print("opencode v" + oc_version if v2 else oc_version)
    sys.exit(0)

args = [a for a in sys.argv[2:] if a != "--global"]
if v2 and args[:1] == ["add"]:
    args = args[1:]
spec = args[0] if args else ""
with open(os.environ["FERRY_TEST_RECORD"], "w") as f:
    json.dump({
        "argv": sys.argv[1:],
        "opencode_config": os.environ.get("OPENCODE_CONFIG"),
        "xdg_cache_home": os.environ.get("XDG_CACHE_HOME"),
        "xdg_config_home": os.environ.get("XDG_CONFIG_HOME"),
        "xdg_data_home": os.environ.get("XDG_DATA_HOME"),
        "xdg_state_home": os.environ.get("XDG_STATE_HOME"),
        "cwd": os.getcwd(),
    }, f)

if os.environ.get("FERRY_TEST_STUB_FAIL") == "1":
    print("Install failed")
    print('Could not install "%s"' % spec)
    print("git dep preparation failed")
    sys.exit(1)

if v2 and (sys.argv[2:3] != ["add"] or "--global" in sys.argv):
    print("Unrecognized flag: --global in command opencode plugin")
    sys.exit(1)
if v2 and "://" in spec:
    print("Package must be an npm registry package or Git package specifier")
    sys.exit(1)
if not v2 and "--global" not in sys.argv:
    print("this stub only takes the 1.x form")
    sys.exit(1)

# The package lands under node_modules/<the spec's NAME half>, exactly as the
# real install does for a name-prefixed tarball spec.
pkg = spec.split("@", 1)[0]
root = os.path.join(
    os.path.normpath(os.path.join(os.environ["XDG_CACHE_HOME"], "opencode",
                                  "packages", spec)),
    "node_modules", pkg)
if v2:
    root = os.path.join(os.environ["XDG_CACHE_HOME"], "opencode", "npm", spec,
                        "1796598525053", "node_modules", pkg)
os.makedirs(os.path.join(root, "dist"), exist_ok=True)
with open(os.path.join(root, "package.json"), "w") as f:
    json.dump({"name": pkg,
               "version": os.environ.get("FERRY_TEST_STUB_VERSION", "1.5.3")}, f)
halves = ["goal-plugin.js", "goal-tui.js"]
# A cache that installed the SERVER half and not the TUI half: the shape the
# pre-install must report, and the one the TUI copy must refuse to make.
if os.environ.get("FERRY_TEST_STUB_NO_TUI") == "1":
    halves.remove("goal-tui.js")
for half in halves:
    open(os.path.join(root, "dist", half), "w").close()
print("Plugin package ready")
print("Installed %s" % spec)
'''


class GoalPluginStubCase(FerryOpencodeCase):
    """A fake `opencode` on PATH that populates the package cache like the real
    one: <cache>/opencode/packages/<spec>/node_modules/<pkg> with
    a package.json and both dist halves."""

    PLUGIN = TestGoalPlugin.PLUGIN

    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.dir, "stubbin")
        os.makedirs(self.bin, exist_ok=True)
        self.stub = os.path.join(self.bin, "opencode")
        with open(self.stub, "w") as f:
            f.write(STUB_OPENCODE)
        os.chmod(self.stub, 0o755)
        self.record = os.path.join(self.dir, "stub-record.json")

    def run_install(self, *extra, fail=False, version=None, no_tui=False,
                    opencode=None, **kw):
        env = {
            "PATH": self.bin + os.pathsep + os.environ.get("PATH", ""),
            "FERRY_TEST_RECORD": self.record,
            # Deliberately SET, so "the pre-install unsets it" is a real claim
            # instead of a value that was never there. `opencode plugin`
            # patches whatever config this points at.
            "OPENCODE_CONFIG": os.path.join(self.dir, "must-not-be-patched.json"),
        }
        if fail:
            env["FERRY_TEST_STUB_FAIL"] = "1"
        if version:
            env["FERRY_TEST_STUB_VERSION"] = version
        if no_tui:
            env["FERRY_TEST_STUB_NO_TUI"] = "1"
        if opencode:
            env["FERRY_TEST_STUB_OC_VERSION"] = opencode
        return self.run_ferry(*extra, install=True, env_extra=env, **kw)

    def recorded(self):
        with open(self.record) as f:
            return json.load(f)


class TestGoalPluginPreInstall(GoalPluginStubCase):
    """Writing a spec installs nothing. This is what makes the failure visible.

    A plugin that fails to install during a normal opencode start is published
    as a Session event and never logged (plugin/index.ts:198-201 -> :139-141,
    no-op reporters at :191-192), the entry is dropped (loader.ts:234) and npm
    plugins are never retried (loader.ts:178) - which is exactly how v1.29.4
    shipped a spec that had never once loaded. `opencode plugin <spec> --global`
    is the only production entry point that PRINTS the real error.
    """

    def test_it_runs_opencode_plugin_with_the_spec_and_global(self):
        self.run_install()
        argv = self.recorded()["argv"]
        self.assertEqual(argv[0], "plugin")
        self.assertIn(self.PLUGIN, argv)
        self.assertIn("--global", argv)

    def test_opencode_config_is_unset_for_the_child(self):
        """Otherwise `opencode plugin` patches the operator's live config with a
        second copy of the entry ferry has just written."""
        self.run_install()
        self.assertIsNone(self.recorded()["opencode_config"])

    def test_the_child_gets_a_throwaway_config_data_and_state_home(self):
        self.run_install()
        rec = self.recorded()
        for key in ("xdg_config_home", "xdg_data_home", "xdg_state_home"):
            self.assertIsNotNone(rec[key], key)
            self.assertNotEqual(rec[key], self.xdg_config, key)
            self.assertNotIn(rec[key], (self.dir, self.xdg_cache, self.xdg_data), key)

    def test_the_child_keeps_the_real_package_cache(self):
        """The sandbox is for the config patch, NOT for the package cache:
        populating the real cache is the entire point of installing early."""
        self.run_install()
        self.assertEqual(self.recorded()["xdg_cache_home"], self.xdg_cache)

    def test_a_successful_install_is_reported_with_the_cached_version(self):
        out = self.run_install()
        self.assertIn("installed opencode-goal-pro-max-complete-plugin 1.5.3", out)
        self.assertIn("ready for next opencode start", out)
        self.assertNotIn("WARNING", out)

    def test_a_wrong_version_in_the_cache_is_reported_not_hidden(self):
        """Control for the line above: it must read the manifest, not echo the
        ref it was asked for."""
        out = self.run_install(version="0.9.0")
        self.assertIn("WARNING", out)
        self.assertIn("0.9.0", out)

    def test_a_failing_install_warns_and_still_exits_zero(self):
        # run_ferry already asserts rc == 0; the config was written correctly
        # and an offline laptop must not turn a good bootstrap into a red one.
        out = self.run_install(fail=True)
        self.assertIn("WARNING", out)
        self.assertIn("git dep preparation failed", out)
        self.assertIn("opencode will retry on next start", out)

    def test_no_install_skips_it_entirely(self):
        self.run_ferry("--no-install", env_extra={
            "PATH": self.bin + os.pathsep + os.environ.get("PATH", ""),
            "FERRY_TEST_RECORD": self.record,
        })
        self.assertFalse(os.path.exists(self.record))

    def test_a_local_fork_does_not_trigger_an_upstream_install(self):
        fork = "/Users/someone/code/opencode-goal-plugin/dist/server.js"
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [fork]}, f)
        self.run_install()
        self.assertFalse(os.path.exists(self.record))


class TestGoalPluginOpenCode2(GoalPluginStubCase):
    """OpenCode 2 installs plugins with a different command (issue #10).

    2.2.5 rejects `opencode plugin <spec> --global`. Its form is `opencode
    plugin add <package>`, which takes a registry or Git package and refuses the
    tarball spec 1.x gets. It also caches elsewhere:
    <cache>/opencode/npm/<spec>/<timestamp>/node_modules/<pkg>.
    """

    NPM = "opencode-goal-pro-max-complete-plugin@1.5.3"
    V2 = "2.2.5"

    def setUp(self):
        super().setUp()
        self.oc_dir = os.path.join(self.xdg_config, "opencode")
        self.global_cfg = os.path.join(self.oc_dir, "opencode.json")
        self.copy = os.path.join(self.xdg_data, "ferry", "opencode-goal-plugin")

    def install2(self, **kw):
        kw.setdefault("config", self.global_cfg)
        return self.run_install(opencode=self.V2, **kw)

    def plugins(self, name="opencode.json"):
        with open(os.path.join(self.oc_dir, name)) as f:
            return json.load(f)["plugin"]

    def seed_cache(self, stamp, version):
        root = os.path.join(self.xdg_cache, "opencode", "npm", self.NPM, stamp,
                            "node_modules", "opencode-goal-pro-max-complete-plugin")
        os.makedirs(os.path.join(root, "dist"))
        with open(os.path.join(root, "package.json"), "w") as f:
            json.dump({"version": version}, f)
        for half in ("goal-plugin.js", "goal-tui.js"):
            open(os.path.join(root, "dist", half), "w").close()

    def test_it_uses_plugin_add_with_the_registry_spec(self):
        out = self.install2()
        self.assertEqual(self.recorded()["argv"], ["plugin", "add", self.NPM])
        self.assertIn("installed opencode-goal-pro-max-complete-plugin 1.5.3", out)
        self.assertNotIn("WARNING", out)
        self.assertEqual(self.plugins(), [self.NPM])

    def test_version_1_keeps_the_global_form_and_the_tarball(self):
        self.run_install(config=self.global_cfg, opencode="1.19.0")
        self.assertEqual(self.recorded()["argv"], ["plugin", self.PLUGIN, "--global"])
        self.assertEqual(self.plugins(), [self.PLUGIN])

    def test_the_tui_copy_is_made_from_the_2x_cache(self):
        self.install2()
        self.assertEqual(self.plugins("tui.json"), ["file://" + self.copy])
        self.assertTrue(os.path.exists(os.path.join(self.copy, "dist", "goal-tui.js")))

    def test_the_newest_cached_install_is_the_one_checked(self):
        """Timestamps compare as numbers: "999" sorts last as text."""
        self.seed_cache("999", "0.9.0")
        self.seed_cache("1700000000000", "0.9.1")
        out = self.install2()
        self.assertNotIn("WARNING", out)
        with open(os.path.join(self.copy, "package.json")) as f:
            self.assertEqual(json.load(f)["version"], "1.5.3")

    def test_upgrading_opencode_moves_the_entry_and_downgrading_moves_it_back(self):
        self.run_install(config=self.global_cfg)
        self.assertEqual(self.plugins(), [self.PLUGIN])
        out = self.install2()
        self.assertEqual(self.plugins(), [self.NPM])
        self.assertNotIn("copy holds", out)      # same version, nothing stale
        self.run_install(config=self.global_cfg)
        self.assertEqual(self.plugins(), [self.PLUGIN])

    def test_a_failing_install_warns_and_still_exits_zero(self):
        out = self.install2(fail=True)
        self.assertIn("WARNING: the goal plugin is NOT installed", out)
        self.assertIn("`opencode plugin add` exited 1", out)
        self.assertEqual(self.plugins(), [self.NPM])

    def test_the_version_check_does_not_touch_the_real_dirs(self):
        """`opencode --version` creates its config, data, state and cache dirs."""
        self.install2()
        with open(self.record + ".version") as f:
            xdg = json.load(f)
        for key in ("CONFIG", "DATA", "STATE", "CACHE"):
            self.assertIn("XDG_%s_HOME" % key, xdg)
            self.assertNotIn(self.dir, xdg["XDG_%s_HOME" % key])

    def test_an_unreadable_version_falls_back_to_the_1x_form(self):
        self.run_install(config=self.global_cfg, opencode="unknown")
        self.assertEqual(self.recorded()["argv"], ["plugin", self.PLUGIN, "--global"])

    # OpenCode 2 reads cli.json, and copies tui.json into it only when there is
    # no cli.json yet. After that a tui.json entry is never seen.
    def write_cli(self, plugins):
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(os.path.join(self.oc_dir, "cli.json"), "w") as f:
            json.dump({"plugins": plugins}, f)

    def test_an_existing_cli_json_without_the_plugin_is_reported(self):
        self.write_cli(["other"])
        out = self.install2()
        self.assertIn("sidebar panel will not load", out)
        self.assertIn("file://" + self.copy, out)
        with open(os.path.join(self.oc_dir, "cli.json")) as f:
            self.assertEqual(json.load(f), {"plugins": ["other"]})

    def test_a_tarball_entry_in_cli_json_is_reported_as_one_to_replace(self):
        # Ferry up to v1.56.1 left the tarball in tui.json when the 2.x install
        # failed, and OpenCode copied it into cli.json. The panel can't load from
        # there ("Cannot find package 'solid-js'", seen on 2.2.5).
        tarball = f"opencode-goal-pro-max-complete-plugin@{TestGoalPlugin.TARBALL}"
        self.write_cli(["other", tarball])
        out = self.install2()
        self.assertIn("sidebar panel will not load", out)
        self.assertIn(f'Replace "{tarball}"', out)
        self.assertIn("file://" + self.copy, out)
        with open(os.path.join(self.oc_dir, "cli.json")) as f:
            self.assertEqual(json.load(f), {"plugins": ["other", tarball]})

    def test_no_cli_json_note_when_there_is_nothing_to_fix(self):
        self.assertNotIn("sidebar panel will not load", self.install2())
        self.write_cli(["file://" + self.copy])
        self.assertNotIn("sidebar panel will not load", self.install2())
        self.write_cli([])
        self.assertNotIn("sidebar panel will not load",
                         self.run_install(config=self.global_cfg))


class TestGoalPluginTuiCopy(GoalPluginStubCase):
    """tui.json must NOT name the spec: the TUI half cannot load from the cache.

    opencode installs a package at `<cache>/opencode/packages/<spec verbatim>/
    node_modules/<pkg>` (packages/core/src/npm.ts:43-47,79), so the canonical
    tarball spec's directory contains the component
    `opencode-goal-plugin@https:`. Bun's runtime plugin runner splits a module
    path at the FIRST colon into `namespace:path`, so a module under a colon
    path never reaches opentui's host-module shim (plugin/tui/runtime.ts:47),
    which is what rewrites `import ... from "solid-js"` into
    `opentui:runtime-module:solid-js`. Bun's native resolver then fails with
    `Cannot find package 'solid-js'` and the sidebar is silently dropped — while
    the SERVER half loads from that very spec, which is what hid it in v1.30.1.
    Reproduced with the same bundle copied byte-for-byte: a colon-free directory
    loads, `/tmp/x/https:/x/...` and `/tmp/x/a:b/...` do not.

    So opencode.json keeps the spec and tui.json gets a file:// URL for the
    colon-free copy ferry maintains under $XDG_DATA_HOME/ferry/.
    """

    REF = TestGoalPlugin.REF
    PKG = TestGoalPlugin.PKG
    MARKER = ".ferry-goal-plugin"

    def setUp(self):
        super().setUp()
        self.oc_dir = os.path.join(self.xdg_config, "opencode")
        self.global_cfg = os.path.join(self.oc_dir, "opencode.json")
        self.tui = os.path.join(self.oc_dir, "tui.json")
        self.copy = os.path.join(self.xdg_data, "ferry", "opencode-goal-plugin")
        # Spelled out rather than round-tripped through pathlib, so a bug shared
        # with the implementation's as_uri() call cannot pass. Safe because the
        # scratch path has no character percent-encoding would touch — asserted.
        self.assertNotIn(":", self.copy)
        self.assertNotIn("#", self.copy)
        self.assertEqual(self.copy, urllib.parse.quote(self.copy))
        self.uri = "file://" + self.copy

    def read_tui(self):
        with open(self.tui) as f:
            return json.load(f)

    def seed_copy(self, version=None, marker_spec=None, leftover=None, pkg=None):
        """A managed copy already on disk, as a previous run would have left it."""
        os.makedirs(os.path.join(self.copy, "dist"), exist_ok=True)
        with open(os.path.join(self.copy, "package.json"), "w") as f:
            json.dump({"name": pkg or self.PKG, "version": version or "1.5.3"}, f)
        open(os.path.join(self.copy, "dist", "goal-tui.js"), "w").close()
        open(os.path.join(self.copy, "dist", "goal-plugin.js"), "w").close()
        if leftover:
            open(os.path.join(self.copy, leftover), "w").close()
        with open(os.path.join(self.copy, self.MARKER), "w") as f:
            f.write("%s\n%s\n%s\n" % (marker_spec or self.PLUGIN,
                                      "v" + (version or "1.5.3"), pkg or self.PKG))

    def copy_version(self):
        with open(os.path.join(self.copy, "package.json")) as f:
            return json.load(f)["version"]

    def fingerprint(self):
        """Every file in the copy with its size and mtime, for a no-touch claim."""
        out = {}
        for root, _dirs, files in os.walk(self.copy):
            for name in files:
                p = os.path.join(root, name)
                st = os.stat(p)
                out[os.path.relpath(p, self.copy)] = (st.st_size, st.st_mtime_ns)
        return out

    # ── the install path ──────────────────────────────────────────────────
    def test_an_install_run_points_tui_json_at_a_copy_it_made(self):
        out = self.run_install(config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [self.uri])
        # The CONTROL that makes the line above mean something: opencode.json
        # keeps the tarball spec, because the SERVER half resolves out of the
        # cache next to the `zod` installed with it.
        with open(self.global_cfg) as f:
            self.assertEqual(json.load(f)["plugin"], [self.PLUGIN])
        self.assertTrue(os.path.isfile(os.path.join(self.copy, self.MARKER)))
        self.assertEqual(self.copy_version(), "1.5.3")
        self.assertTrue(os.path.exists(os.path.join(self.copy, "dist", "goal-tui.js")))
        self.assertIn("TUI plugin: %s (1.5.3) -> %s" % (self.copy, self.tui), out)

    def test_the_marker_records_the_spec_the_copy_came_from(self):
        """A copy with no provenance cannot be refreshed on a ref bump, and
        cannot be told apart from a directory somebody else put there."""
        self.run_install(config=self.global_cfg)
        with open(os.path.join(self.copy, self.MARKER)) as f:
            self.assertEqual(f.read().splitlines(),
                             [self.PLUGIN, self.REF, self.PKG])

    def test_a_second_install_run_is_idempotent(self):
        self.run_install(config=self.global_cfg)
        out = self.run_install(config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [self.uri])
        self.assertNotIn("WARNING", out)

    # ── --no-install ──────────────────────────────────────────────────────
    def test_no_install_on_a_fresh_machine_keeps_the_spec_and_says_pending(self):
        out = self.run_ferry("--no-install", config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [self.PLUGIN])
        self.assertIn("tui.json: spec, TUI copy pending install", out)
        self.assertNotIn(self.uri, out)
        self.assertFalse(os.path.exists(self.copy))

    def test_no_install_with_a_good_copy_uses_it_and_touches_nothing(self):
        self.seed_copy()
        before = self.fingerprint()
        out = self.run_ferry("--no-install", config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [self.uri])
        self.assertIn("tui.json: " + self.uri, out)
        self.assertNotIn("pending install", out)
        self.assertEqual(self.fingerprint(), before)

    # ── refusals ──────────────────────────────────────────────────────────
    def test_a_directory_without_the_marker_is_left_alone(self):
        """The managed path could be someone's checkout. Ferry deletes only what
        it can prove it wrote."""
        os.makedirs(self.copy, exist_ok=True)
        theirs = os.path.join(self.copy, "not-ours.txt")
        with open(theirs, "w") as f:
            f.write("mine")
        out = self.run_install(config=self.global_cfg)
        self.assertIn("not ferry's", out)
        self.assertIn("left alone", out)
        with open(theirs) as f:                      # control: still theirs
            self.assertEqual(f.read(), "mine")
        self.assertFalse(os.path.exists(os.path.join(self.copy, "package.json")))
        self.assertEqual(self.read_tui()["plugin"], [self.PLUGIN])

    def test_a_colon_in_the_data_home_falls_back_to_the_spec(self):
        """A managed path with a ':' in it reproduces the very Bun bug the copy
        exists to dodge, so there is no point making one."""
        bad = os.path.join(self.dir, "a:b")
        os.makedirs(bad, exist_ok=True)
        out = self.run_install(config=self.global_cfg, xdg_data=bad)
        self.assertIn("contains ':' or '#'", out)
        self.assertEqual(self.read_tui()["plugin"], [self.PLUGIN])
        self.assertFalse(os.path.exists(os.path.join(bad, "ferry")))
        # Control: the pre-install still ran, so this is a TUI-copy refusal and
        # not a run that fell over before it got there.
        self.assertIn("installed opencode-goal-pro-max-complete-plugin 1.5.3", out)

    def test_a_cache_without_the_tui_bundle_is_reported_not_copied(self):
        out = self.run_install(config=self.global_cfg, no_tui=True)
        self.assertIn("TUI plugin: not copied", out)
        self.assertIn("goal-tui.js", out)
        self.assertEqual(self.read_tui()["plugin"], [self.PLUGIN])
        self.assertFalse(os.path.exists(self.copy))

    # ── a ref bump ────────────────────────────────────────────────────────
    def test_a_stale_copy_is_replaced_wholesale_and_named(self):
        self.seed_copy(version="0.9.0", leftover="gone-in-1.5.3.js")
        out = self.run_install(config=self.global_cfg)
        self.assertIn("copy holds 0.9.0, expected 1.5.3", out)
        self.assertIn("refreshed after the install below", out)
        self.assertEqual(self.copy_version(), "1.5.3")
        self.assertEqual(self.read_tui()["plugin"], [self.uri])
        # Wholesale, not merged: a file the old version shipped is gone.
        self.assertFalse(os.path.exists(os.path.join(self.copy, "gone-in-1.5.3.js")))

    def test_no_install_with_a_stale_copy_says_how_to_fix_it(self):
        self.seed_copy(version="0.9.0")
        out = self.run_ferry("--no-install", config=self.global_cfg)
        self.assertIn("copy holds 0.9.0, expected 1.5.3", out)
        self.assertIn("rerun without --no-install", out)
        self.assertEqual(self.copy_version(), "0.9.0")   # nothing refreshed it

    def test_a_current_copy_prints_no_stale_note(self):
        """Control for the two above: the note must key on the VERSION, not on
        the copy merely existing."""
        self.seed_copy()
        out = self.run_ferry("--no-install", config=self.global_cfg)
        self.assertNotIn("copy holds", out)

    # ── the managed entry is ferry's, every other path is not ─────────────
    def test_a_managed_entry_in_opencode_json_is_migrated_to_the_spec(self):
        """The server half must never load from the copy: its dependencies were
        installed beside it in the cache, not beside the copy."""
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(self.global_cfg, "w") as f:
            json.dump({"plugin": [self.uri]}, f)
        self.run_ferry("--no-install", config=self.global_cfg)
        with open(self.global_cfg) as f:
            self.assertEqual(json.load(f)["plugin"], [self.PLUGIN])

    def test_the_managed_entry_and_the_spec_collapse_to_one_in_tui_json(self):
        self.seed_copy()
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(self.tui, "w") as f:
            json.dump({"plugin": [self.PLUGIN, self.uri]}, f)
        self.run_ferry("--no-install", config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [self.uri])

    def test_a_managed_tuple_entry_keeps_its_options(self):
        self.seed_copy()
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(self.tui, "w") as f:
            json.dump({"plugin": [[self.PLUGIN, {"enabled": True}]]}, f)
        self.run_ferry("--no-install", config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [[self.uri, {"enabled": True}]])

    def test_the_install_rewrite_keeps_tuple_options_too(self):
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(self.tui, "w") as f:
            json.dump({"plugin": [[self.PLUGIN, {"enabled": True}]]}, f)
        self.run_install(config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [[self.uri, {"enabled": True}]])

    def test_someone_elses_path_entries_are_untouched_in_both_files(self):
        """A `file://` URL and an absolute path that are NOT ferry's managed
        copy are forks, and forks are never rewritten."""
        theirs = ["file:///Users/someone/code/my-fork",
                  "/Users/someone/plugins/tidy.js"]
        os.makedirs(self.oc_dir, exist_ok=True)
        for path in (self.global_cfg, self.tui):
            with open(path, "w") as f:
                json.dump({"plugin": list(theirs)}, f)
        self.run_ferry("--no-install", config=self.global_cfg)
        with open(self.global_cfg) as f:
            self.assertEqual(json.load(f)["plugin"], theirs + [self.PLUGIN])
        self.assertEqual(self.read_tui()["plugin"], theirs + [self.PLUGIN])

    def test_a_local_fork_is_mirrored_into_tui_json_verbatim(self):
        """When a fork satisfies the server half it satisfies the TUI half too,
        and ferry has no copy of somebody's fork to point at."""
        fork = "/Users/someone/code/opencode-goal-plugin/dist/server.js"
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(self.global_cfg, "w") as f:
            json.dump({"plugin": [fork]}, f)
        out = self.run_ferry("--no-install", config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [fork])
        self.assertIn("upstream not added", out)
        self.assertFalse(os.path.exists(self.copy))

    # ── a LOCAL install of the pro-max plugin (its own installer's entry) ──
    USER_INSTALL = TestGoalPlugin.USER_INSTALL
    OLD_PLUGIN = TestGoalPlugin.OLD_PLUGIN

    def test_a_user_install_in_both_files_drops_the_spec_and_the_managed_copy(self):
        """Case (d), the live host's shape: tui.json holds the installer's
        file:// entry AND ferry's managed copy, opencode.json the installer's
        entry AND ferry's dead spec. Both files end with the user entry alone,
        and nothing is pre-installed or copied."""
        self.seed_copy(version="0.11.0", marker_spec=self.OLD_PLUGIN,
                       pkg=TestGoalPlugin.OLD_PKG)
        os.makedirs(self.oc_dir, exist_ok=True)
        with open(self.global_cfg, "w") as f:
            json.dump({"plugin": [self.USER_INSTALL, self.OLD_PLUGIN]}, f)
        with open(self.tui, "w") as f:
            json.dump({"plugin": [self.USER_INSTALL, self.uri]}, f)
        out = self.run_install(config=self.global_cfg)
        with open(self.global_cfg) as f:
            self.assertEqual(json.load(f)["plugin"], [self.USER_INSTALL])
        self.assertEqual(self.read_tui()["plugin"], [self.USER_INSTALL])
        self.assertFalse(os.path.exists(self.record), "pre-install ran")
        self.assertEqual(self.copy_version(), "0.11.0")   # not refreshed either
        self.assertIn("provided by " + self.USER_INSTALL, out)
        self.assertNotIn("copy holds", out)
        self.assertNotIn("pre-installing", out)

    def test_a_user_install_only_in_tui_json_keeps_opencode_jsons_cache(self):
        """tui.json alone holding a user path drops the spec THERE, but
        opencode.json still points at the canonical cache directory - which
        must not be purged as a 'migrated' spec."""
        self.run_install(config=self.global_cfg)
        canon = os.path.join(self.packages_root(), *TestGoalPluginCacheHygiene
                             .CANONICAL_REL.split(os.sep))
        installed = os.path.join(canon, "node_modules", self.PKG, "package.json")
        self.assertTrue(os.path.exists(installed), installed)
        with open(self.tui, "w") as f:
            json.dump({"plugin": [self.USER_INSTALL, self.PLUGIN, self.uri]}, f)
        out = self.run_ferry("--no-install", config=self.global_cfg)
        self.assertEqual(self.read_tui()["plugin"], [self.USER_INSTALL])
        with open(self.global_cfg) as f:
            self.assertEqual(json.load(f)["plugin"], [self.PLUGIN])
        self.assertTrue(os.path.exists(installed), out)

    def test_an_old_repos_copy_is_refreshed_to_the_new_plugin(self):
        """Every host ferry v1.43.0 wired holds a 0.11.0 copy of the OLD
        package. The version compare must refresh it to 1.5.3 of the new one."""
        self.seed_copy(version="0.11.0", marker_spec=self.OLD_PLUGIN,
                       pkg=TestGoalPlugin.OLD_PKG)
        out = self.run_install(config=self.global_cfg)
        self.assertIn("copy holds 0.11.0, expected 1.5.3", out)
        self.assertEqual(self.copy_version(), "1.5.3")
        with open(os.path.join(self.copy, "package.json")) as f:
            self.assertEqual(json.load(f)["name"], self.PKG)
        with open(os.path.join(self.copy, self.MARKER)) as f:
            self.assertEqual(f.read().splitlines(), [self.PLUGIN, self.REF, self.PKG])
        self.assertEqual(self.read_tui()["plugin"], [self.uri])

    def test_the_canonical_cache_directory_survives_the_tui_rewrite(self):
        """tui.json moving off the spec is NOT a migration: opencode.json still
        points at that cache directory, and purging it would leave an offline
        laptop with no plugin at all."""
        self.run_install(config=self.global_cfg)
        canon = os.path.join(self.packages_root(), *TestGoalPluginCacheHygiene
                             .CANONICAL_REL.split(os.sep))
        installed = os.path.join(canon, "node_modules", self.PKG, "package.json")
        self.assertTrue(os.path.exists(installed), installed)
        out = self.run_ferry("--no-install", config=self.global_cfg)
        self.assertTrue(os.path.exists(installed), out)
        self.assertNotIn("Cache purged", out)


class TestSnapshots(FerryOpencodeCase):
    JSONC = (
        "{\n"
        "  // a comment json.dump can never round-trip\n"
        '  "theme": "tokyonight",\n'
        '  "permission": { "bash": "ask" },\n'   # trailing comma next line
        "}\n"
    )

    def test_no_snapshot_when_there_was_no_config(self):
        self.run_ferry()
        self.assertEqual(self.snapshots(), [])

    def test_original_is_preserved_verbatim_including_comments(self):
        with open(self.cfg, "w") as f:
            f.write(self.JSONC)
        self.run_ferry()
        snaps = self.snapshots()
        self.assertEqual(len(snaps), 1)
        with open(os.path.join(self.dir, snaps[0])) as f:
            self.assertEqual(f.read(), self.JSONC)
        # ...and the JSONC still parsed, so the takeover actually applied
        self.assertEqual(self.read()["model"], "ferry/heavy")
        self.assertEqual(self.read()["permission"], {"bash": "ask"})
        self.assertEqual(self.read()["theme"], "tokyonight")

    def test_snapshot_is_named_for_its_target(self):
        # A literal `opencode.<ts>.jsonc` for every target would collide across
        # the cloud/local/default profiles that share ~/.config/ferry.
        other = os.path.join(self.dir, "opencode-local.json")
        with open(other, "w") as f:
            json.dump({}, f)
        self.run_ferry("--local", config=other)
        self.assertTrue(all(s.startswith("opencode-local.") for s in self.snapshots()),
                        f"snapshot not named for its target: {self.snapshots()}")

    def test_same_second_reruns_do_not_collide(self):
        with open(self.cfg, "w") as f:
            json.dump({}, f)
        for _ in range(3):
            self.run_ferry()
        self.assertEqual(len(self.snapshots()), 3)

    def test_retention_prunes_the_oldest(self):
        with open(self.cfg, "w") as f:
            json.dump({}, f)
        for _ in range(5):
            self.run_ferry("--keep", "2")
        self.assertEqual(len(self.snapshots()), 2)

    def test_a_device_key_replacing_the_master_redacts_it_in_every_snapshot(self):
        # v1.39.0 migration: the master must not survive in a snapshot — the
        # one written now or an older one — but the snapshots stay (redacted).
        master, device = "sk-snap-master", "fk-mbp-" + "d" * 32
        with open(self.cfg, "w") as f:
            json.dump({}, f)
        self.run_ferry("--key", master)
        self.run_ferry("--key", master)          # an older snapshot holding it
        out = self.run_ferry("--key", device)
        snaps = self.snapshots()
        self.assertEqual(len(snaps), 3)
        texts = [open(os.path.join(self.dir, s)).read() for s in snaps]
        self.assertFalse(any(master in t for t in texts), "master survived in a snapshot")
        self.assertEqual(sum("<redacted: replaced by ferry device key>" in t
                             for t in texts), 2)
        self.assertIn(device, open(self.cfg).read())
        self.assertNotIn(master, out)

    def test_a_master_rewrite_does_not_redact(self):
        # Control: without a device key replacing it, the master stays.
        with open(self.cfg, "w") as f:
            json.dump({}, f)
        self.run_ferry("--key", "sk-snap-master")
        self.run_ferry("--key", "sk-snap-master")
        texts = [open(os.path.join(self.dir, s)).read() for s in self.snapshots()]
        self.assertTrue(any("sk-snap-master" in t for t in texts))
        self.assertFalse(any("redacted" in t for t in texts))

    def test_a_users_own_jsonc_file_is_not_pruned(self):
        # Retention matches the timestamp SHAPE, not a "opencode.*.jsonc" glob,
        # which would delete a user's notes file sitting in the same directory.
        bystander = os.path.join(self.dir, "opencode.notes.jsonc")
        with open(bystander, "w") as f:
            f.write("// mine\n{}\n")
        with open(self.cfg, "w") as f:
            json.dump({}, f)
        for _ in range(4):
            self.run_ferry("--keep", "1")
        self.assertTrue(os.path.exists(bystander))


class TestPhantomScoutPin(unittest.TestCase):
    """`scout` is not an opencode agent and must not come back.

    opencode 1.18.23's schema names exactly plan/build/general/explore/title/
    summary/compaction under `agent`, and the shipped binary contains no
    "scout" string at all. Ferry pinned `agent.scout` in two places; the pin
    landed in additionalProperties and was never read.

    `light`/`standard` are a DIFFERENT thing and must not be caught by this
    guard: they are custom subagents ferry declares deliberately, and a custom
    agent is legitimately absent from the built-in list. What distinguishes
    them from a phantom pin is that they carry `mode: "subagent"` and a
    description — the fields opencode reads for a user-declared agent — so this
    class checks the two populations separately.
    """

    def _sources(self):
        for path in (FERRY,
                     os.path.join(REPO, "lib", "ferry-integrate.zsh"),
                     os.path.join(REPO, "client-bootstrap.sh")):
            with open(path) as f:
                yield path, f.read()

    def test_nothing_pins_a_scout_agent(self):
        # The one allowed mention is the list of old pins ferry REMOVES.
        for path, text in self._sources():
            text = text.replace('RETIRED_AGENTS = ("scout",)\n', "")
            self.assertNotIn('"scout"', text,
                             f"{os.path.basename(path)} pins a phantom scout agent")

    def test_generated_ferry_is_in_sync_with_lib(self):
        # `ferry` is a build artifact; an edit to lib/ that was never built is
        # invisible to every client, which fetches the single file.
        proc = subprocess.run(["zsh", os.path.join(REPO, "build.zsh"), "--check"],
                              capture_output=True, text=True, cwd=REPO, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_bootstrap_no_longer_writes_configs_itself(self):
        # One writer. If the bootstrap grows its own json.dump of a profile
        # again, it will silently eat user keys on every re-run.
        with open(os.path.join(REPO, "client-bootstrap.sh")) as f:
            text = f.read()
        self.assertNotIn("opencode-cloud.json\": {", text)
        self.assertIn("ferry\" opencode", text)


class TestAgentKeysAreRealOrDeclared(FerryOpencodeCase):
    """Every key ferry writes under `agent` is either an opencode built-in or a
    properly DECLARED custom subagent. This is the generalisation of the scout
    bug: an unknown key lands in additionalProperties and is never read, so a
    typo'd or invented name costs nothing and does nothing.
    """

    def test_no_agent_key_is_an_undeclared_invention(self):
        self.run_ferry()
        agent = self.read()["agent"]
        for name, spec in agent.items():
            if name in BUILTIN_AGENTS:
                continue
            self.assertIn(name, CUSTOM_AGENTS,
                          f"{name} is neither an opencode built-in nor a "
                          f"custom agent ferry declares")
            # A custom agent opencode will actually surface: mode + description.
            self.assertEqual(spec.get("mode"), "subagent", name)
            self.assertTrue(spec.get("description"), name)

    def test_ferry_pins_exactly_the_builtins_it_means_to(self):
        # Six pinned to a lane, plus `general` disabled. If opencode renames a
        # built-in, this is the assertion that notices.
        self.run_ferry()
        agent = self.read()["agent"]
        pinned_builtins = {n for n in agent if n in BUILTIN_AGENTS}
        self.assertEqual(pinned_builtins, BUILTIN_AGENTS)
        for name in BUILTIN_AGENTS - set(DISABLED_AGENTS):
            self.assertTrue(agent[name]["model"].startswith("ferry/"), name)
        for name in DISABLED_AGENTS:
            self.assertNotIn("model", agent[name],
                             "a disabled agent must not also carry a lane pin")


class TestFleetHeaders(FerryOpencodeCase):
    """v1.26.0 — `ferry opencode` bakes X-Ferry-Client / X-Ferry-Fleet into
    provider.ferry.options.headers so the front door's fleet resolver
    (front/ferry_front.py, per docs/superpowers/specs/2026-09-04-fleets-design.md
    §4/§6) can identify the caller and honour a one-shot FERRY_FLEET override.
    """

    def host_home(self):
        # No ~/.config/ferry/client.json at all: CLIENT_MODE=0, so CLIENT_NAME
        # resolves to the literal "host" (lib/ferry-core.zsh).
        home = tempfile.mkdtemp(prefix="ferry-oc-hosthome-")
        self.addCleanup(shutil.rmtree, home, True)
        return home

    def client_home_named(self, name):
        home = tempfile.mkdtemp(prefix="ferry-oc-clienthome-")
        self.addCleanup(shutil.rmtree, home, True)
        fdir = os.path.join(home, ".config", "ferry")
        os.makedirs(fdir)
        prof = {"host": "127.0.0.1", "port": str(self.port), "name": name}
        with open(os.path.join(fdir, "client.json"), "w") as f:
            json.dump(prof, f)
        return home

    def test_headers_present_with_the_exact_fleet_placeholder(self):
        home = self.host_home()
        self.run_ferry(home=home)
        with open(self.cfg) as f:
            raw = f.read()
        # Byte-for-byte on the RAW file text: opencode substitutes "{env:VAR}"
        # itself at load time, so ferry must never resolve or mangle it.
        self.assertIn('"X-Ferry-Fleet": "{env:FERRY_FLEET}"', raw)
        headers = self.read()["provider"]["ferry"]["options"]["headers"]
        self.assertEqual(headers, {
            "X-Ferry-Client": "host",
            "X-Ferry-Fleet": "{env:FERRY_FLEET}",
        })

    def test_a_pre_existing_options_key_survives_while_stale_headers_are_replaced(self):
        home = self.host_home()
        with open(self.cfg, "w") as f:
            json.dump({
                "provider": {"ferry": {"options": {
                    "foo": "keep",
                    "headers": {"X-Ferry-Client": "stale", "X-Stale-Only": "gone"},
                }}},
            }, f)
        self.run_ferry(home=home)
        opts = self.read()["provider"]["ferry"]["options"]
        self.assertEqual(opts["foo"], "keep")
        self.assertEqual(opts["headers"], {
            "X-Ferry-Client": "host",
            "X-Ferry-Fleet": "{env:FERRY_FLEET}",
        })

    def test_no_client_profile_names_the_caller_host(self):
        home = self.host_home()
        self.run_ferry(home=home)
        headers = self.read()["provider"]["ferry"]["options"]["headers"]
        self.assertEqual(headers["X-Ferry-Client"], "host")

    def test_a_named_client_profile_names_the_client(self):
        home = self.client_home_named("laptop")
        self.run_ferry(home=home)
        headers = self.read()["provider"]["ferry"]["options"]["headers"]
        self.assertEqual(headers["X-Ferry-Client"], "laptop")


class TestGoalSkillInstall(FerryOpencodeCase):
    """v1.32.0 - `ferry opencode` installs the using-the-goal-plugin skill.

    The plugin is only half the feature. It injects the <goal_continuation>
    block, exposes the goal_* tools and draws the sidebar panel; it says nothing
    about how big a plan step should be, what evidence closes one, or what
    [goal:evidence] / [goal:complete] / [goal:blocked] and the budget mean. The
    skill is that doctrine, and it rides with the plugin so a host that wires
    /goal cannot end up with the tools and no instructions.

    The destination is GLOBAL - $HOME/.config/opencode/skill/, singular, like
    the guardrails installer - which every case here proves incidentally: the
    config being written lives in a scratch directory that is NOT under the
    sandbox HOME, so a destination derived from --config could not land there.
    """

    SRC = os.path.join(REPO, "opencode", "skills", "using-the-goal-plugin",
                       "SKILL.md")
    LINE = "    Skill:   ~/.config/opencode/skill/using-the-goal-plugin/SKILL.md"
    # The no-checkout line names client-bootstrap.sh's DEFAULT SCOPE, not the
    # script outright: --profiles-only ships no skill at all and says so, so an
    # unqualified promise here would be contradicted by the bootstrap's own
    # report a few lines later in the same run.
    MISSING = ("    Skill:   using-the-goal-plugin not installed here "
               "(no checkout); the client copy ships in client-bootstrap.sh's "
               "default scope")
    # A local fork of the plugin: ferry adds nothing to the config, so there is
    # no ferry-wired /goal to document. Same string TestGoalPlugin uses.
    LOCAL_FORK = "/Users/someone/code/opencode-goal-plugin/dist/server.js"

    def checkout(self, with_skill=True):
        """A copy of the built CLI in its own directory = a fake $APP_DIR."""
        root = os.path.join(self.dir, "checkout")
        os.makedirs(root, exist_ok=True)
        binary = os.path.join(root, "ferry")
        shutil.copy(FERRY, binary)
        if with_skill:
            d = os.path.join(root, "opencode", "skills", "using-the-goal-plugin")
            os.makedirs(d, exist_ok=True)
            shutil.copy(self.SRC, os.path.join(d, "SKILL.md"))
        return binary

    def installed(self):
        return os.path.join(self.home, ".config", "opencode", "skill",
                            "using-the-goal-plugin", "SKILL.md")

    def test_the_repo_ships_the_skill_the_installer_copies(self):
        # Control for every case below: they build their fake checkout out of
        # this file, so if it ever moved they would all pass by installing
        # nothing from a source that no longer exists.
        self.assertTrue(os.path.isfile(self.SRC), self.SRC)

    def test_a_run_with_a_checkout_installs_the_skill_byte_for_byte(self):
        out = self.run_ferry(ferry_bin=self.checkout())
        self.assertIn(self.LINE, out)
        with open(self.SRC, "rb") as f:
            want = f.read()
        with open(self.installed(), "rb") as f:
            got = f.read()
        self.assertEqual(got, want,
                         "the installed skill must be the checkout's file, byte for byte")

    def test_a_second_run_refreshes_a_stale_copy(self):
        # The destination is ferry's, not the user's: an edit there is
        # overwritten, which is what makes the checkout the source of truth.
        os.makedirs(os.path.dirname(self.installed()), exist_ok=True)
        with open(self.installed(), "w") as f:
            f.write("stale\n")
        self.run_ferry(ferry_bin=self.checkout())
        with open(self.SRC, "rb") as f:
            want = f.read()
        with open(self.installed(), "rb") as f:
            self.assertEqual(f.read(), want)

    def test_without_a_checkout_it_says_so_and_writes_nothing(self):
        # A client downloads the CLI as a plain file into ~/.local/bin, so
        # $APP_DIR has no opencode/ beside it. Silence there would read as "the
        # skill is installed"; client-bootstrap.sh is what ships the client copy.
        out = self.run_ferry(ferry_bin=self.checkout(with_skill=False))
        self.assertIn(self.MISSING, out)
        self.assertFalse(os.path.exists(self.installed()))
        self.assertFalse(os.path.exists(os.path.dirname(self.installed())),
                         "an empty skill directory reads as an install to opencode")

    def test_a_quiet_caller_gets_the_install_without_the_report_line(self):
        # host-reset.sh, client-bootstrap.sh and client-reset.sh each run this
        # command once per config target - three to five fresh processes, which
        # the in-process guard cannot see across - and each reports the skill
        # itself, once. FERRY_GOAL_SKILL_QUIET is how they say so. It must
        # silence the LINE and nothing else: the file still lands, on every
        # target, or a reset would stop refreshing a stale copy.
        # Control: test_a_run_with_a_checkout_installs_the_skill_byte_for_byte
        # is the same run without the variable, and it asserts the line.
        out = self.run_ferry(ferry_bin=self.checkout(),
                             env_extra={"FERRY_GOAL_SKILL_QUIET": "1"})
        self.assertNotIn("Skill:", out)
        with open(self.SRC, "rb") as f:
            want = f.read()
        with open(self.installed(), "rb") as f:
            self.assertEqual(f.read(), want,
                             "quiet must suppress the report, not the install")

    def test_a_quiet_caller_silences_the_no_checkout_line_too(self):
        # The client side of the same problem, and the one that was actually
        # wrong out loud: on a client this line is what repeated once per
        # target. Control: test_without_a_checkout_it_says_so_and_writes_nothing
        # is the same run without the variable, and it asserts the line.
        out = self.run_ferry(ferry_bin=self.checkout(with_skill=False),
                             env_extra={"FERRY_GOAL_SKILL_QUIET": "1"})
        self.assertNotIn("Skill:", out)
        self.assertFalse(os.path.exists(self.installed()))

    def test_no_default_installs_nothing(self):
        # --no-default wires the provider and leaves the takeover keys alone, so
        # it adds no plugin either: there is nothing for the skill to describe.
        out = self.run_ferry("--no-default", ferry_bin=self.checkout())
        self.assertNotIn("Skill:", out)
        self.assertFalse(os.path.exists(self.installed()))

    def test_a_local_fork_of_the_plugin_installs_nothing(self):
        # Ferry adds no entry when the user already runs their own build, so it
        # has not wired /goal on this host and must not claim the doctrine for
        # a plugin whose behaviour it does not control.
        with open(self.cfg, "w") as f:
            json.dump({"plugin": [self.LOCAL_FORK]}, f)
        out = self.run_ferry(ferry_bin=self.checkout())
        self.assertIn("upstream not added", out)   # the fork really was detected
        self.assertNotIn("Skill:", out)
        self.assertFalse(os.path.exists(self.installed()))

    def _local_install(self, pkg_name):
        """A real directory shaped like the pro-max installer's, holding a
        package.json with `pkg_name`, wired into the config as a file:// URL."""
        d = os.path.join(self.dir, "share", "opencode-goal-pro-max-complete-plugin")
        os.makedirs(os.path.join(d, "dist"), exist_ok=True)
        with open(os.path.join(d, "package.json"), "w") as f:
            json.dump({"name": pkg_name, "version": "1.5.3"}, f)
        with open(self.cfg, "w") as f:
            json.dump({"plugin": ["file://" + d]}, f)

    def test_a_local_install_of_the_pinned_package_still_gets_the_skill(self):
        # The pro-max installer's own copy IS the plugin ferry pins, so the
        # doctrine applies even though ferry wrote no spec and installed nothing.
        self._local_install("opencode-goal-pro-max-complete-plugin")
        out = self.run_ferry(ferry_bin=self.checkout())
        self.assertIn("local install", out)
        self.assertIn(self.LINE, out)
        with open(self.SRC, "rb") as f, open(self.installed(), "rb") as g:
            self.assertEqual(g.read(), f.read())

    def test_a_local_install_under_another_package_name_gets_no_skill(self):
        # Control for the case above: same path shape, a fork's package name.
        self._local_install("my-goal-fork")
        out = self.run_ferry(ferry_bin=self.checkout())
        self.assertIn("local install", out)
        self.assertNotIn("Skill:", out)
        self.assertFalse(os.path.exists(self.installed()))


class TestGoalSkillFromFerryInstall(unittest.TestCase):
    """The OTHER entry point: `ferry install`.

    `install` and `opencode` are sibling top-level dispatch entries -
    `cmd_install` never calls `cmd_opencode` - so a host that runs the installer
    and not the takeover would get the fan-out guardrails and no goal doctrine.
    `_ferry_install_opencode_guardrails` therefore calls the skill installer
    itself, which also makes both of them reachable in ONE process, hence the
    one-report-line guard.

    Extracted as a FRAGMENT and sourced, because `ferry install` proper writes
    launchd plists and symlinks into ~/.local/bin; the two functions under test
    depend on nothing but $APP_DIR and $HOME.
    """

    FRAG_START = "_ferry_install_opencode_guardrails() {"
    FRAG_END = "\n# _ferry_install_host_wrappers"

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ferry-goalskill-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        with open(FERRY) as f:
            built = f.read()
        i = built.index(self.FRAG_START)
        j = built.index(self.FRAG_END, i)
        self.frag = os.path.join(self.dir, "frag.zsh")
        with open(self.frag, "w") as f:
            f.write(built[i:j] + "\n")
        self.home = os.path.join(self.dir, "home")
        os.makedirs(self.home, exist_ok=True)

    def checkout(self, goal_skill=True):
        """A fake $APP_DIR: the guardrails installer needs its own two files or
        it returns early, so they are always written."""
        root = os.path.join(self.dir, "checkout")
        os.makedirs(os.path.join(root, "opencode", "command"), exist_ok=True)
        with open(os.path.join(root, "opencode", "command", "fan-out.md"), "w") as f:
            f.write("fan-out\n")
        sub = os.path.join(root, "opencode", "skills", "spawning-subagents")
        os.makedirs(sub, exist_ok=True)
        with open(os.path.join(sub, "SKILL.md"), "w") as f:
            f.write("spawning\n")
        if goal_skill:
            goal = os.path.join(root, "opencode", "skills", "using-the-goal-plugin")
            os.makedirs(goal, exist_ok=True)
            shutil.copy(TestGoalSkillInstall.SRC, os.path.join(goal, "SKILL.md"))
        return root

    def run_calls(self, *calls, checkout=None):
        probe = os.path.join(self.dir, "probe.zsh")
        with open(probe, "w") as f:
            f.write(f'source "{self.frag}"\n' + "\n".join(calls) + "\n")
        env = dict(os.environ)
        env["HOME"] = self.home
        env["APP_DIR"] = checkout
        p = subprocess.run(["zsh", probe], capture_output=True, text=True, env=env)
        self.assertEqual(p.returncode, 0, f"{p.stdout}\n{p.stderr}")
        return p.stdout

    def installed(self):
        return os.path.join(self.home, ".config", "opencode", "skill",
                            "using-the-goal-plugin", "SKILL.md")

    def test_the_guardrails_installer_installs_the_goal_skill_too(self):
        out = self.run_calls("_ferry_install_opencode_guardrails",
                             checkout=self.checkout())
        self.assertIn(TestGoalSkillInstall.LINE, out)
        with open(TestGoalSkillInstall.SRC, "rb") as f:
            want = f.read()
        with open(self.installed(), "rb") as f:
            self.assertEqual(f.read(), want)

    def test_both_entry_points_in_one_process_report_once(self):
        # A second copy is harmless; a second report line is noise that reads as
        # two different installs.
        out = self.run_calls("_ferry_install_opencode_guardrails",
                             "_ferry_install_goal_skill",
                             checkout=self.checkout())
        self.assertEqual(out.count("    Skill:   "), 1, out)

    def test_a_checkout_without_the_goal_skill_still_gets_the_guardrails(self):
        # Control: the two installs are independent, so a missing goal skill
        # must not swallow the guardrails the same function just wrote.
        out = self.run_calls("_ferry_install_opencode_guardrails",
                             checkout=self.checkout(goal_skill=False))
        self.assertIn(TestGoalSkillInstall.MISSING, out)
        self.assertIn("opencode guardrails installed", out)
        self.assertTrue(os.path.exists(os.path.join(
            self.home, ".config", "opencode", "skill", "spawning-subagents",
            "SKILL.md")))
        self.assertFalse(os.path.exists(self.installed()))


class TestGoalPluginPinResolves(unittest.TestCase):
    """The pinned tarball must still exist upstream.

    v1.43.1: the plugin repo was renamed, the old URL went 404, and every
    `ferry opencode` kept writing a spec opencode could not install, while the
    offline suite stayed green. This reads the URL out of the source, so it
    follows the next bump, and skips (not passes) when the network is down.
    """

    def pinned_url(self):
        with open(os.path.join(REPO, "lib", "ferry-integrate.zsh")) as f:
            src = f.read()
        repo = re.search(r'^GOAL_PLUGIN_REPO = "([^"]+)"', src, re.M).group(1)
        ref = re.search(r'^GOAL_PLUGIN_REF = "([^"]+)"', src, re.M).group(1)
        return f"https://github.com/{repo}/archive/refs/tags/{ref}.tar.gz"

    def test_the_pinned_tarball_downloads(self):
        import urllib.error
        import urllib.request
        url = self.pinned_url()
        req = urllib.request.Request(url, method="HEAD")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                status = r.status
        except urllib.error.HTTPError as e:
            self.fail(f"{url} -> HTTP {e.code}: bump GOAL_PLUGIN_REPO/REF")
        except (urllib.error.URLError, OSError) as e:
            self.skipTest(f"network unavailable: {e}")
        self.assertEqual(status, 200, url)

    def test_the_pinned_version_is_on_the_npm_registry(self):
        """OpenCode 2 gets `<pkg>@<version>`, so the same pin has to exist there."""
        import urllib.error
        import urllib.request
        with open(os.path.join(REPO, "lib", "ferry-integrate.zsh")) as f:
            src = f.read()
        pkg = re.search(r'^GOAL_PLUGIN_PKG = "([^"]+)"', src, re.M).group(1)
        ref = re.search(r'^GOAL_PLUGIN_REF = "v([^"]+)"', src, re.M).group(1)
        url = f"https://registry.npmjs.org/{pkg}/{ref}"
        try:
            with urllib.request.urlopen(url, timeout=15) as r:
                self.assertEqual(json.load(r)["version"], ref)
        except urllib.error.HTTPError as e:
            self.fail(f"{url} -> HTTP {e.code}: publish the pinned version to npm")
        except (urllib.error.URLError, OSError) as e:
            self.skipTest(f"network unavailable: {e}")


if __name__ == "__main__":
    if not os.path.exists(FERRY):
        sys.exit("built ./ferry not found — run ./build.zsh first")
    unittest.main(verbosity=2)

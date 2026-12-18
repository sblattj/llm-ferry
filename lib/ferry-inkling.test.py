#!/usr/bin/env python3
"""v1.55.0 (#7): Inkling 2 Mini is the ONLY local chat model.

Pins the shape the issue asked for, against the BUILT ferry, the route
template and the bootstrap scripts:
  * one MLX server fronts both local lane names (local-orch, local-sub);
  * it serves lmstudio-community/Inkling-2-Mini-MLX-4bit with the built DSpark
    drafter as --draft-model and --draft-block-size 5;
  * mlx-vlm is pinned to the version the lane is verified against;
  * the retired Qwen3.8 / Nemotron lanes, their port (8093) and the nemotron
    batching patch are gone from every install and serve path;
  * the drafter build is real: a stubbed hf + mlx_vlm.split_mtp run produces
    the drafter dir, and a second run is a no-op.
"""
import os
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INKLING = "lmstudio-community/Inkling-2-Mini-MLX-4bit"


def read(rel):
    with open(os.path.join(ROOT, rel)) as f:
        return f.read()


def fn(src, name):
    m = re.search(r"^%s\(\) \{\n.*?^\}$" % re.escape(name), src, re.S | re.M)
    assert m, "%s not found" % name
    return m.group(0)


def core_value(var):
    """Resolve one lib/ferry-core.zsh default under a clean zsh env."""
    script = ("HOME=/h; unset XDG_DATA_HOME LOCAL_MODEL_ORCH LOCAL_DRAFT_ORCH "
              "LOCAL_DRAFT_BLOCK_ORCH LOCAL_MODEL_SUB LOCAL_DRAFT_SOURCE\n")
    for line in read("lib/ferry-core.zsh").splitlines():
        if re.match(r"^(LOCAL_MODEL_ORCH|LOCAL_DRAFT_SOURCE|LOCAL_DRAFT_ORCH|"
                    r"LOCAL_DRAFT_BLOCK_ORCH|LOCAL_MODEL_SUB|MLX_VLM_VERSION)=", line):
            script += line + "\n"
    script += 'print -r -- "${%s}"\n' % var
    r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True,
                       text=True, timeout=30, env={"PATH": os.environ["PATH"]})
    return r.stdout.strip()


class TestCoreDefaults(unittest.TestCase):
    def test_local_model_is_inkling(self):
        self.assertEqual(core_value("LOCAL_MODEL_ORCH"), INKLING)

    def test_local_sub_is_the_same_model(self):
        self.assertEqual(core_value("LOCAL_MODEL_SUB"), INKLING)

    def test_drafter_lives_in_durable_xdg_data_not_tmp(self):
        self.assertEqual(core_value("LOCAL_DRAFT_ORCH"),
                         "/h/.local/share/llm-ferry/drafters/Inkling-2-Mini-DSpark")

    def test_draft_block_is_five(self):
        self.assertEqual(core_value("LOCAL_DRAFT_BLOCK_ORCH"), "5")

    def test_mlx_vlm_is_pinned(self):
        self.assertEqual(core_value("MLX_VLM_VERSION"), "0.8.1")

    def test_the_sub_port_is_gone(self):
        self.assertNotRegex(read("lib/ferry-core.zsh"), r"(?m)^LOCAL_SUB_PORT=")


class TestBuiltFerry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.src = read("ferry")

    def test_launch_passes_the_draft_block_only_with_a_draft(self):
        body = fn(self.src, "_ferry_launch_local_ondemand")
        self.assertIn('[[ -n "$draft" && -n "$draft_block" ]] && '
                      'mlargs+=(--draft-block-size "$draft_block")', body)

    def test_launch_still_binds_loopback_only(self):
        body = fn(self.src, "_ferry_launch_local_ondemand")
        code = "\n".join(l for l in body.splitlines() if not l.lstrip().startswith("#"))
        self.assertIn("--host 127.0.0.1", code)
        self.assertNotIn("0.0.0.0", code)

    def test_every_local_orch_launch_passes_the_block(self):
        # A call may wrap with backslash continuations; take it whole.
        calls = [re.sub(r"\\\n\s*", " ", m) for m in
                 re.findall(r'_ferry_launch_local_ondemand "local-orch" ((?:[^\n]*\\\n)*[^\n]*)', self.src)]
        self.assertTrue(calls)
        for c in calls:
            self.assertIn('"$LOCAL_DRAFT_ORCH"', c)
            # the block is the 12th argument; the snapshot settings follow it
            self.assertIn('"$LOCAL_DRAFT_BLOCK_ORCH"', c)

    def test_no_separate_local_sub_server(self):
        self.assertNotIn('_ferry_launch_local_ondemand "local-sub"', self.src)
        self.assertNotIn("$LOCAL_SUB_PORT", self.src)

    def test_nemotron_patch_is_gone(self):
        self.assertNotIn("_ferry_patch_nemotron_batching", self.src)

    def test_install_pins_mlx_vlm_and_builds_the_drafter(self):
        body = fn(self.src, "cmd_install")
        self.assertIn('uv tool install "mlx-vlm==$MLX_VLM_VERSION"', body)
        self.assertIn('download_model "$LOCAL_MODEL_ORCH"', body)
        self.assertIn("_ferry_build_local_drafter", body)
        for old in ("Qwen3.8", "Nemotron", "$LOCAL_MODEL_SUB", "$LOCAL_DRAFT\"\n"):
            self.assertNotIn(old, body)


class TestDrafterBuild(unittest.TestCase):
    """Run _ferry_build_local_drafter for real with stubbed hf and python."""

    def run_build(self, tmp, out):
        uvtools = os.path.join(tmp, "uvtools")
        pybin = os.path.join(uvtools, "mlx-vlm", "bin")
        os.makedirs(pybin)
        calls = os.path.join(tmp, "calls.log")
        with open(os.path.join(pybin, "python"), "w") as f:
            f.write('#!/bin/zsh\necho "split $*" >> %s\n'
                    'while (( $# )); do [[ $1 == --output ]] && o=$2; shift; done\n'
                    'mkdir -p "$o" && touch "$o/model.safetensors" "$o/config.json"\n'
                    % calls)
        os.chmod(os.path.join(pybin, "python"), 0o755)
        stubs = (
            'uv() { [[ "$1 $2" == "tool dir" ]] && echo %s; }\n'
            'hf() { echo "hf $*" >> %s; }\n' % (uvtools, calls))
        script = (stubs + "LOCAL_DRAFT_ORCH=%s\nLOCAL_DRAFT_SOURCE=thinkingmachines/Inkling-2-Mini\n"
                  % out + fn(read("ferry"), "_ferry_build_local_drafter")
                  + "\n_ferry_build_local_drafter\n")
        env = {"PATH": os.environ["PATH"], "TMPDIR": tmp, "HOME": tmp}
        r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True,
                           text=True, timeout=30, env=env)
        log = open(calls).read() if os.path.exists(calls) else ""
        return r, log

    def test_builds_from_only_the_mtp_files_then_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "share", "drafters", "D")
            r, log = self.run_build(tmp, out)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("hf download thinkingmachines/Inkling-2-Mini config.json "
                          "mtp.safetensors tokenizer.json tokenizer_config.json", log)
            self.assertRegex(log, r"split -m mlx_vlm\.split_mtp --model \S+ --output " + re.escape(out))
            self.assertTrue(os.path.isfile(os.path.join(out, "model.safetensors")))
            leftovers = [d for d in os.listdir(tmp) if d.startswith("ferry-drafter.")]
            self.assertEqual(leftovers, [], "the temp source dir must be removed")
            # second run: same out dir, drafter present -> no hf, no split
            os.remove(os.path.join(tmp, "calls.log"))
            shutil.rmtree(os.path.join(tmp, "uvtools"))
            r2, log2 = self.run_build(tmp, out)
            self.assertEqual(r2.returncode, 0)
            self.assertIn("already built", r2.stdout)
            self.assertEqual(log2, "")


class TestRouteTemplate(unittest.TestCase):
    def test_both_local_lanes_front_the_one_inkling_server(self):
        cfg = yaml.safe_load(read("litellm-route-example.yaml"))
        local = {d["model_name"]: d["litellm_params"] for d in cfg["model_list"]
                 if d["model_name"] in ("local-orch", "local-sub")}
        self.assertEqual(set(local), {"local-orch", "local-sub"})
        for name, p in local.items():
            self.assertEqual(p["model"], "openai/" + INKLING, name)
            self.assertEqual(p["api_base"], "http://127.0.0.1:8092/v1", name)


OLD_LOCAL = """\
model_list:
  - model_name: flash
    litellm_params:
      model: openrouter/some/flash   # untouched
  - model_name: local-orch
    litellm_params:
      model: openai/mlx-community/Qwen3.8-27B-nvfp4
      api_base: http://127.0.0.1:8092/v1
      api_key: "local"
  - model_name: "local-sub"   # quoted, with a comment
    litellm_params:
      model: openai/mlx-community/NVIDIA-Nemotron-3-Nano-30B-A3B-NVFP4
      api_base: http://127.0.0.1:8093/v1   # the old sub port
  - model_name: mine
    litellm_params:
      model: openai/mlx-community/Qwen3.8-27B-nvfp4
      api_base: http://127.0.0.1:8093/v1
"""


class TestRouteMigration(unittest.TestCase):
    """host-reset rewrites ONLY the retired local deployments, with a backup."""

    def migrate(self, text):
        m = re.search(r"^migrate_retired_local_lanes\(\) \{\n.*?^\}$",
                      read("host-reset.sh"), re.S | re.M)
        self.assertIsNotNone(m, "migrate_retired_local_lanes is missing")
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        cfg = os.path.join(tmp, "litellm.yaml")
        with open(cfg, "w") as f:
            f.write(text)
        script = "ROUTE_CONFIG=%s\n%s\nmigrate_retired_local_lanes\n" % (cfg, m.group(0))
        r = subprocess.run(["zsh", "-f", "-c", script], capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        baks = [n for n in os.listdir(tmp) if n.endswith(".ferry.bak")]
        return open(cfg).read(), r.stdout, baks

    def deployments(self, text):
        return {d["model_name"]: d["litellm_params"]
                for d in yaml.safe_load(text)["model_list"]}

    def test_retired_lanes_move_to_inkling_on_8092(self):
        new, out, baks = self.migrate(OLD_LOCAL)
        d = self.deployments(new)
        for lane in ("local-orch", "local-sub"):
            self.assertEqual(d[lane]["model"], "openai/" + INKLING, lane)
            self.assertEqual(d[lane]["api_base"], "http://127.0.0.1:8092/v1", lane)
        self.assertEqual(len(baks), 1, "a changed config must leave one backup")
        self.assertIn("# the old sub port", new, "comments must survive")
        self.assertIn("migrated 3 line(s)", out)  # 2 models + the :8093 port

    def test_other_deployments_are_left_alone(self):
        new, _, _ = self.migrate(OLD_LOCAL)
        d = self.deployments(new)
        self.assertEqual(d["mine"]["model"], "openai/mlx-community/Qwen3.8-27B-nvfp4")
        self.assertEqual(d["mine"]["api_base"], "http://127.0.0.1:8093/v1")
        self.assertEqual(d["flash"]["model"], "openrouter/some/flash")

    def test_second_run_is_a_no_op_without_backup(self):
        once, _, _ = self.migrate(OLD_LOCAL)
        twice, out, baks = self.migrate(once)
        self.assertEqual(once, twice)
        self.assertEqual(baks, [])
        self.assertIn("nothing retired to migrate", out)

    def test_the_v1_54_template_migrates_to_the_v1_55_local_lanes(self):
        r = subprocess.run(["git", "-C", ROOT, "show", "v1.54.0:litellm-route-example.yaml"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            self.skipTest("v1.54.0 tag not available in this checkout")
        new, _, _ = self.migrate(r.stdout)
        got = {k: v for k, v in self.deployments(new).items()
               if k in ("local-orch", "local-sub")}
        want = {k: v for k, v in self.deployments(read("litellm-route-example.yaml")).items()
                if k in ("local-orch", "local-sub")}
        self.assertEqual(got, want)


SCHEM_LOCAL = """model_list:
  - model_name: schematron
    litellm_params:
      model: openai/pchamart/schematron8B-mlx-8bit
      api_base: http://127.0.0.1:8100/v1
      api_key: "local"      # placeholder
      temperature: 0
      timeout: 900
    model_info:
      public: true
      id: local-schematron-mlx

  # -- schematron-cloud: comment that belongs to the next item --
  - model_name: schematron-cloud
    litellm_params:
      model: openrouter/inference-net/schematron-v2-turbo
      api_key: os.environ/OPENROUTER_API_KEY
    model_info:
      id: or-schematron-v2-turbo
"""

SCHEM_OPERATOR = """model_list:
  - model_name: schematron
    litellm_params:
      model: openrouter/some/other-extractor
      api_key: os.environ/OPENROUTER_API_KEY
    model_info:
      id: my-own
"""


class TestSchematronMigration(unittest.TestCase):
    """A `schematron` deployment still on the retired :8100 backend moves off-box."""

    migrate = TestRouteMigration.migrate
    deployments = TestRouteMigration.deployments

    def test_local_schematron_becomes_the_cloud_deployment(self):
        new, out, baks = self.migrate(SCHEM_LOCAL)
        cfg = yaml.safe_load(new)
        dep = {d["model_name"]: d for d in cfg["model_list"]}
        p = dep["schematron"]["litellm_params"]
        self.assertEqual(p["model"], "openrouter/inference-net/schematron-v2-turbo")
        self.assertEqual(p["api_key"], "os.environ/OPENROUTER_API_KEY")
        self.assertNotIn("api_base", p)
        self.assertEqual(dep["schematron"]["model_info"]["id"],
                         "or-schematron-v2-turbo-primary")
        self.assertEqual(len(baks), 1)
        self.assertIn("schematron: moved off the retired local backend", out)

    def test_the_next_item_and_its_comment_survive(self):
        new, _, _ = self.migrate(SCHEM_LOCAL)
        self.assertIn("# -- schematron-cloud: comment that belongs to the next item --", new)
        d = self.deployments(new)
        self.assertEqual(d["schematron-cloud"]["model"],
                         "openrouter/inference-net/schematron-v2-turbo")
        ids = [x["model_info"]["id"] for x in yaml.safe_load(new)["model_list"]]
        self.assertEqual(len(ids), len(set(ids)), "model_info ids must stay unique")

    def test_an_operator_schematron_is_left_alone(self):
        new, out, baks = self.migrate(SCHEM_OPERATOR)
        self.assertEqual(new, SCHEM_OPERATOR)
        self.assertEqual(baks, [])

    def test_second_run_is_a_no_op(self):
        once, _, _ = self.migrate(SCHEM_LOCAL)
        twice, out, baks = self.migrate(once)
        self.assertEqual(once, twice)
        self.assertEqual(baks, [])

    def test_the_v1_54_template_migrates_to_the_v1_55_extraction_lanes(self):
        r = subprocess.run(["git", "-C", ROOT, "show", "v1.54.0:litellm-route-example.yaml"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            self.skipTest("v1.54.0 tag not available in this checkout")
        new, _, _ = self.migrate(r.stdout)
        keep = ("schematron", "schematron-cloud")
        got = {d["model_name"]: d for d in yaml.safe_load(new)["model_list"]
               if d["model_name"] in keep}
        want = {d["model_name"]: d for d in
                yaml.safe_load(read("litellm-route-example.yaml"))["model_list"]
                if d["model_name"] in keep}
        self.assertEqual(got, want)


class TestStandaloneScripts(unittest.TestCase):
    def test_bootstrap_pins_mlx_vlm_and_fetches_only_inkling(self):
        s = read("host-bootstrap.sh")
        self.assertIn('MLX_VLM_VERSION="0.8.1"', s)
        self.assertIn('uv tool install "mlx-vlm==$MLX_VLM_VERSION"', s)
        self.assertIn('download_model "%s"' % INKLING, s)
        self.assertIn("mlx_vlm.split_mtp", s)
        for old in ("Qwen3.8", "Nemotron", "nemotron_h"):
            self.assertNotIn(old, s)

    def test_bootstrap_pin_matches_core(self):
        m = re.search(r'MLX_VLM_VERSION="([^"]+)"', read("host-bootstrap.sh"))
        self.assertEqual(m.group(1), core_value("MLX_VLM_VERSION"))

    def test_host_serve_defaults_to_inkling_with_block_five(self):
        s = read("host-serve.sh")
        self.assertIn('DEFAULT_MODEL="%s"' % INKLING, s)
        self.assertIn('DEFAULT_DRAFT_BLOCK="5"', s)
        self.assertIn('ARGS+=(--draft-block-size "$DRAFT_BLOCK")', s)
        self.assertNotIn("Qwen3.8", s)

    def test_host_reset_probes_one_local_chat_backend(self):
        s = read("host-reset.sh")
        self.assertNotIn("LOCAL_SUB_PORT", s)
        self.assertNotIn("sub_port", s)
        self.assertNotIn("LOCAL_SCHEMATRON_PORT", s)
        self.assertIn('for p in "$LOCAL_ORCH_PORT" 8093 8100; do', s)
        self.assertIn("retired local model server(s) still running", s)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""The litellm install leaves out packages ferry never loads.

Run:  python3 lib/ferry-install-size.test.py

litellm[proxy] pulls in six packages (billing exports, audio length, another web
server, a profiler) that are about half the install.

  1. `ferry install` and host-bootstrap.sh, run with a fake `uv`, both hand uv
     the overrides file, and the file names exactly those six.
  2. uv's own resolver, given that file, drops the six and nothing else. Skips
     without uv or a network.
  3. The front names the package when a config turns on a feature that needs it,
     and says nothing on the shipped example.
  4. The installed litellm holds none of the six, and the front loads there
     with the prometheus callback module loaded. Skips LOUDLY without a trimmed install.
"""
import importlib.util
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OVERRIDES = os.path.join(ROOT, "front", "litellm-overrides.txt")
SIX = {"polars", "polars-runtime-32", "numpy", "soundfile", "granian", "pyroscope-io"}
LITELLM_PYTHON = os.environ.get("FERRY_TEST_LITELLM_PYTHON") or os.path.expanduser(
    "~/.local/share/uv/tools/litellm/bin/python")

spec = importlib.util.spec_from_file_location(
    "ferry_front", os.path.join(ROOT, "front", "ferry_front.py"))
front = importlib.util.module_from_spec(spec)
spec.loader.exec_module(front)


def installed(python):
    code = ("import importlib.metadata as m\n"
            "for d in m.distributions(): print(d.metadata['Name'].lower().replace('_', '-'))")
    out = subprocess.run([python, "-c", code], capture_output=True, text=True)
    return set(out.stdout.split())


class Install(unittest.TestCase):
    def run_with_fake_uv(self, script, *args):
        with tempfile.TemporaryDirectory() as home:
            # A checkout path with a space: uv splits --overrides on spaces.
            repo = os.path.join(home, "my code")
            os.makedirs(os.path.join(repo, "front"))
            for name in ("ferry", "host-bootstrap.sh", "front/litellm-overrides.txt"):
                shutil.copy(os.path.join(ROOT, name), os.path.join(repo, name))
            fake, log = os.path.join(home, "bin"), os.path.join(home, "uv.log")
            os.mkdir(fake)
            for name, body in (("uv", 'printf "%s\\n" "$@" >> "$UV_LOG"; echo END >> "$UV_LOG"\n'
                                'while [ $# -gt 0 ]; do if [ "$1" = --overrides ]; then '
                                'for f in $2; do cat "$f" >> "$UV_LOG.read" || exit 2; done; fi; shift; done'),
                               ("hf", "exit 1"), ("curl", "exit 1")):
                path = os.path.join(fake, name)
                with open(path, "w") as handle:
                    handle.write("#!/bin/sh\n%s\n" % body)
                os.chmod(path, 0o755)
            run = subprocess.run(
                ["zsh", os.path.join(repo, script), *args], capture_output=True, text=True, timeout=120, cwd=home,
                env={"HOME": home, "UV_LOG": log, "PATH": fake + ":/usr/bin:/bin:/usr/sbin:/sbin"})
            with open(log) as handle:
                calls = [c.strip().split("\n") for c in handle.read().split("END\n") if c.strip()]
            read = ""
            if os.path.exists(log + ".read"):
                with open(log + ".read") as handle:
                    read = handle.read()
        self.assertEqual(run.returncode, 0, run.stdout[-1500:] + run.stderr[-1500:])
        calls = [c for c in calls if any(a.startswith("litellm[proxy]") for a in c)]
        self.assertEqual(len(calls), 1, run.stdout[-1500:] + run.stderr[-1500:])
        return calls[0], read

    def test_both_installers_pass_the_overrides_file(self):
        with open(OVERRIDES) as handle:
            shipped = handle.read()
        for script in (("ferry", "install"), ("host-bootstrap.sh",)):
            with self.subTest(script=script[0]):
                call, read = self.run_with_fake_uv(*script)
                self.assertEqual(call[:2], ["tool", "install"])
                self.assertIn("--overrides", call)
                self.assertEqual(read, shipped)
                for kept in ("prisma", "prometheus_client", "--force"):
                    self.assertIn(kept, call)

    def test_the_file_names_exactly_the_six(self):
        with open(OVERRIDES) as handle:
            rows = [line.strip() for line in handle if line.strip() and line[0] != "#"]
        self.assertEqual({r.split(" ; ")[0] for r in rows}, SIX)
        self.assertEqual({r.split(" ; ")[1] for r in rows}, {"sys_platform == 'never'"})

    @unittest.skipUnless(shutil.which("uv"), "uv is not installed")
    def test_uv_drops_the_six_and_nothing_else(self):
        def resolve(*extra):
            run = subprocess.run(
                ["uv", "pip", "compile", "-q", "--no-header", "--no-annotate",
                 "--python-version", "3.13", *extra, "-"],
                input="litellm[proxy]==1.99.0\nprisma\nprometheus_client\n",
                capture_output=True, text=True, timeout=300)
            if run.returncode:
                if any(w in run.stderr.lower() for w in ("connect", "dns", "network", "timed out")):
                    self.skipTest("no network for uv: " + run.stderr[-200:])
                self.fail(run.stderr[-1500:])
            return {line.split("==")[0] for line in run.stdout.split() if "==" in line}
        full, trimmed = resolve(), resolve("--overrides", OVERRIDES)
        self.assertEqual(full - trimmed, SIX)
        self.assertEqual(trimmed - full, set())


class MissingPackageLines(unittest.TestCase):
    def lines(self, text, env=None, have=lambda module: False):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml") as handle:
            handle.write(text)
            handle.flush()
            return front.missing_package_lines(handle.name, env or {}, have)

    def test_each_feature_names_its_package(self):
        audio = "model_list: [{model_name: a, litellm_params: {model: %s}, model_info: {%s}}]"
        cases = [("litellm_settings: {callbacks: [prometheus, %s]}" % name, {}, "polars", name)
                 for name in ("cloudzero", "focus", "mavvrik", "vantage")]
        cases += [("litellm_settings: {success_callback: focus}", {}, "polars", "focus"),
                  (audio % ("openai/whisper-1", ""), {}, "soundfile", "audio"),
                  (audio % ("elevenlabs/scribe_v1", ""), {}, "soundfile", "audio"),
                  ("environment_variables: {LITELLM_ENABLE_PYROSCOPE: 'true'}", {},
                   "pyroscope-io", "Pyroscope"),
                  ("environment_variables: {LITELLM_ENABLE_PYROSCOPE: os.environ/PROFILE}",
                   {"PROFILE": "true"}, "pyroscope-io", "Pyroscope"),
                  ("environment_variables: {LITELLM_ENABLE_PYROSCOPE: os.environ/UNSET}",
                   {"LITELLM_ENABLE_PYROSCOPE": "true"}, "pyroscope-io", "Pyroscope"),
                  ("{litellm_settings: {callbacks: [focus]}, model_list: [null, 1]}", {},
                   "polars", "focus"),
                  (audio % ("openai/x", "mode: audio_transcription"), {}, "soundfile", "audio"),
                  ("{}", {"LITELLM_ENABLE_PYROSCOPE": "true"}, "pyroscope-io", "Pyroscope")]
        for text, env, package, feature in cases:
            with self.subTest(text=text):
                got = self.lines(text, env)
                self.assertEqual(len(got), 1)
                self.assertIn(feature, got[0])
                self.assertIn("'%s>=" % package, got[0])
                self.assertIn("uv pip install --python", got[0])
                self.assertEqual(self.lines(text, env, have=lambda module: True), [])

    def test_no_line_for_lanes_that_need_no_audio_length(self):
        for lane in ("{model: openai/gpt-4o-transcribe}", "{model: openai/describe-7b}",
                     "{model: mistral/voxtral-small-latest}, model_info: {mode: chat}"):
            self.assertEqual(self.lines(
                "model_list: [{model_name: a, litellm_params: %s}]" % lane), [], lane)

    def test_included_files_merge_as_litellm_merges_them(self):
        on, off = ("litellm_settings: {callbacks: [%s]}" % n for n in ("focus", "prometheus"))
        for main, more, count in (("", on, 1), (off, on, 1), (on, off, 0)):
            with self.subTest(main=main, more=more), tempfile.TemporaryDirectory() as tmp:
                for name, text in (("main.yaml", main + "\ninclude: [more.yaml, gone.yaml]"),
                                   ("more.yaml", more)):
                    with open(os.path.join(tmp, name), "w") as handle:
                        handle.write(text)
                got = front.missing_package_lines(
                    os.path.join(tmp, "main.yaml"), {}, lambda module: False)
                self.assertEqual(len(got), count, got)

    def test_quiet_on_the_example_and_on_a_bad_config(self):
        with open(os.path.join(ROOT, "litellm-route-example.yaml")) as handle:
            self.assertEqual(self.lines(handle.read()), [])
        for text in ("", "a: [", "[1]", "model_list: [1]", "litellm_settings: {callbacks: 3}"):
            self.assertEqual(self.lines(text), [])
        self.assertEqual(front.missing_package_lines("/no/such/file", {}), [])


@unittest.skipUnless(os.path.exists(LITELLM_PYTHON),
                     "SKIPPED LOUDLY: %s does not exist" % LITELLM_PYTHON)
class TrimmedInstall(unittest.TestCase):
    def test_front_and_prometheus_load_without_the_six(self):
        if installed(LITELLM_PYTHON) & SIX:
            self.skipTest("SKIPPED LOUDLY: this litellm predates the trimmed install; "
                          "run `ferry install` to refresh it")
        code = ("import sys; sys.path.insert(0, %r)\n"
                "import ferry_front, uvicorn, yaml\n"
                "import litellm.proxy.proxy_server\n"
                "import litellm.integrations.prometheus\n"
                "from litellm.litellm_core_utils.custom_logger_registry import CustomLoggerRegistry\n"
                "print('LOADED')" % os.path.join(ROOT, "front"))
        with tempfile.TemporaryDirectory() as home:
            run = subprocess.run([LITELLM_PYTHON, "-c", code], capture_output=True, text=True,
                                 timeout=300, env={"HOME": home, "PATH": "/usr/bin:/bin",
                                                   "LITELLM_LOCAL_MODEL_COST_MAP": "True"})
        self.assertIn("LOADED", run.stdout, run.stderr[-2000:])


if __name__ == "__main__":
    unittest.main()

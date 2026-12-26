#!/usr/bin/env python3
"""The Claude names in the example route, and the removed Claude login.

Run:  python3 lib/ferry-claude-route.test.py

claude-opus, claude-sonnet and claude-haiku go to OpenRouter with an API key.
Ferry has no Claude subscription login: Anthropic's terms keep that sign-in for
Claude Code and its own apps, so nothing here may bring it back.

  1. The shipped example: each name is an OpenRouter deployment, and nothing in
     the file uses the old claude-oauth/ prefix.
  2. The tree: the login command, token engine and header builder are gone.
  3. The real front (front/ferry_front.py under ferry's litellm venv), started
     on the shipped example with every deployment pointed at a local stub: all
     three names load and answer, streamed and not, with the API key and none
     of Claude Code's headers. Nothing leaves this machine.

Layer 3 needs litellm. The front runs under ferry's litellm venv, and the layer
skips LOUDLY only when that venv does not exist.
"""
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXAMPLE = os.path.join(ROOT, "litellm-route-example.yaml")
LITELLM_PYTHON = os.environ.get("FERRY_TEST_LITELLM_PYTHON") or os.path.expanduser(
    "~/.local/share/uv/tools/litellm/bin/python")
LITELLM_SKIP = ("SKIPPED LOUDLY: %s does not exist, so the real front was NOT "
                "started on the example route" % LITELLM_PYTHON)
KEY = "made-up-openrouter-key"
MASTER = "sk-made-up-master"
NAMES = {
    "claude-opus": "openrouter/anthropic/claude-opus-5.6",
    "claude-sonnet": "openrouter/anthropic/claude-sonnet-5.6",
    "claude-haiku": "openrouter/anthropic/claude-haiku-5.5",
}


def load_example():
    with open(EXAMPLE) as handle:
        return yaml.safe_load(handle)


class ExampleRoute(unittest.TestCase):
    def test_each_name_is_one_openrouter_deployment(self):
        for name, model in NAMES.items():
            rows = [m for m in load_example()["model_list"] if m["model_name"] == name]
            self.assertEqual([m["litellm_params"]["model"] for m in rows], [model])
            params = rows[0]["litellm_params"]
            self.assertEqual(params["api_key"], "os.environ/OPENROUTER_API_KEY")
            self.assertEqual(params["extra_body"], {"provider": {"sort": "throughput"}})
            self.assertTrue(rows[0]["model_info"]["public"])

    def test_every_fallback_names_an_entry_that_exists(self):
        config = load_example()
        names = {m["model_name"] for m in config["model_list"]}
        for entry in config["router_settings"]["fallbacks"]:
            for lane, hops in entry.items():
                self.assertIn(lane, names)
                self.assertNotIn(lane, hops)
                self.assertLessEqual(set(hops), names)

    def test_nothing_uses_the_login_prefix(self):
        with open(EXAMPLE) as handle:
            self.assertNotIn("claude-oauth", handle.read())


class LoginIsGone(unittest.TestCase):
    def test_no_login_files(self):
        for path in ("front/ferry_claude_oauth.py", "front/ferry_claude_provider.py",
                     "lib/ferry-auth-claude.zsh"):
            self.assertFalse(os.path.exists(os.path.join(ROOT, path)), path)

    def test_no_shipped_code_signs_in_or_poses_as_claude_code(self):
        bad = re.compile(r"claude[-_]oauth|auth[-_]claude|claude-cli/|"
                         r"X-Claude-Code-Session-Id|claude-code-20250219")
        paths = [os.path.join(ROOT, "ferry"), os.path.join(ROOT, "build.zsh")]
        for folder, ext in (("front", ".py"), ("lib", ".zsh")):
            base = os.path.join(ROOT, folder)
            paths += [os.path.join(base, f) for f in sorted(os.listdir(base))
                      if f.endswith(ext)]
        for path in paths:
            with open(path, encoding="utf-8") as handle:
                hits = [n for n, line in enumerate(handle, 1) if bad.search(line)]
            self.assertEqual(hits, [], os.path.relpath(path, ROOT))


class Stub(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.seen.append((self.path, body, {k.lower(): v for k, v in self.headers.items()}))
        base = {"id": "stub", "created": 1, "model": body["model"]}
        if body.get("stream"):
            rows = [dict(base, object="chat.completion.chunk", choices=[
                {"index": 0, "delta": {"role": "assistant", "content": "STUB"},
                 "finish_reason": None}]),
                dict(base, object="chat.completion.chunk", choices=[
                    {"index": 0, "delta": {}, "finish_reason": "stop"}])]
            out = "".join("data: %s\n\n" % json.dumps(r) for r in rows) + "data: [DONE]\n\n"
            kind = "text/event-stream"
        else:
            out = json.dumps(dict(base, object="chat.completion", choices=[
                {"index": 0, "finish_reason": "stop",
                 "message": {"role": "assistant", "content": "STUB"}}],
                usage={"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}))
            kind = "application/json"
        data = out.encode()
        self.send_response(200)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@unittest.skipUnless(os.path.exists(LITELLM_PYTHON), LITELLM_SKIP)
class RealFront(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ferry-claude-route-")
        cls.addClassCleanup(shutil.rmtree, cls.tmp, True)
        cls.stub = ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        cls.addClassCleanup(cls.stub.server_close)
        cls.addClassCleanup(cls.stub.shutdown)
        threading.Thread(target=cls.stub.serve_forever, daemon=True).start()

        config = load_example()
        for row in config["model_list"]:
            # Everything but an old login entry goes to the stub, key included:
            # the key still comes from the environment, as it does for a user.
            if not row["litellm_params"]["model"].startswith("claude-oauth/"):
                row["litellm_params"]["api_base"] = (
                    "http://127.0.0.1:%d/v1" % cls.stub.server_port)
        cfg = os.path.join(cls.tmp, "litellm.yaml")
        with open(cfg, "w") as handle:
            yaml.safe_dump(config, handle)

        # A made-up ChatGPT login, so the chatgpt/ entries load too and any
        # refused entry is a real finding.
        login = os.path.join(cls.tmp, "chatgpt")
        os.mkdir(login)
        with open(os.path.join(login, "auth.json"), "w") as handle:
            json.dump({"access_token": "made-up", "refresh_token": "made-up",
                       "id_token": "made-up", "account_id": "made-up",
                       "expires_at": int(time.time()) + 86400}, handle)

        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            cls.port = probe.getsockname()[1]
        dead = "http://127.0.0.1:1"
        env = {"PATH": os.environ["PATH"], "HOME": cls.tmp,
               "LITELLM_LOCAL_MODEL_COST_MAP": "True", "HTTPS_PROXY": dead,
               "HTTP_PROXY": dead, "NO_PROXY": "127.0.0.1,localhost",
               "LITELLM_MASTER_KEY": MASTER, "CHATGPT_TOKEN_DIR": login}
        with open(EXAMPLE) as handle:
            for name in re.findall(r"os\.environ/(\w+)", handle.read()):
                env.setdefault(name, "made-up")
        env["OPENROUTER_API_KEY"] = KEY
        cls.log = os.path.join(cls.tmp, "front.log")
        with open(cls.log, "w") as out:
            cls.front = subprocess.Popen(
                [LITELLM_PYTHON, os.path.join(ROOT, "front", "ferry_front.py"),
                 "--config", cfg, "--host", "127.0.0.1", "--port", str(cls.port)],
                env=env, stdout=out, stderr=subprocess.STDOUT)
        cls.addClassCleanup(cls.stop)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline and cls.front.poll() is None:
            try:
                if cls.call("/health/liveliness")[0] == 200:
                    return
            except OSError:
                pass
            time.sleep(0.5)
        raise AssertionError("the front did not come up:\n" + cls.read_log()[-3000:])

    @classmethod
    def stop(cls):
        cls.front.terminate()
        try:
            cls.front.wait(20)
        except subprocess.TimeoutExpired:
            cls.front.kill()
            cls.front.wait()

    @classmethod
    def read_log(cls):
        with open(cls.log) as handle:
            return handle.read()

    @classmethod
    def call(cls, path, body=None):
        request = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (cls.port, path),
            data=json.dumps(body).encode() if body else None,
            headers={"Authorization": "Bearer " + MASTER, "content-type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=60) as reply:
                return reply.status, reply.read().decode()
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode()

    def test_every_entry_loads(self):
        self.assertNotIn("Error creating deployment", self.read_log())
        status, text = self.call("/model/info")
        self.assertEqual(status, 200, text[:300])
        loaded = {m["model_name"]: m["litellm_params"]["model"]
                  for m in json.loads(text)["data"]}
        self.assertEqual({n: loaded.get(n) for n in NAMES}, NAMES)

    def test_each_name_answers_with_the_key_and_no_claude_code_headers(self):
        for name, model in NAMES.items():
            for stream in (False, True):
                with self.subTest(name=name, stream=stream):
                    del Stub.seen[:]
                    status, text = self.call("/v1/chat/completions", {
                        "model": name, "stream": stream, "max_tokens": 8,
                        "messages": [{"role": "user", "content": "hi"}]})
                    self.assertEqual(status, 200, text[:300])
                    self.assertIn("STUB", text)
                    self.assertEqual(len(Stub.seen), 1)
                    _, body, headers = Stub.seen[0]
                    self.assertEqual(body["model"], model.split("/", 1)[1])
                    self.assertEqual(bool(body.get("stream")), stream)
                    self.assertEqual("data: [DONE]" in text, stream)
                    self.assertEqual(headers["authorization"], "Bearer " + KEY)
                    self.assertNotIn("claude-cli", headers.get("user-agent", ""))
                    for gone in ("x-claude-code-session-id", "anthropic-beta", "x-app"):
                        self.assertNotIn(gone, headers)


if __name__ == "__main__":
    unittest.main()

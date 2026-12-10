#!/usr/bin/env python3
"""GitHub Copilot subscription provider (#15): engine, hook and live front tests.

Run:  python3 lib/ferry-copilot-provider.test.py

Three layers, all against a local stub of GitHub and the Copilot API. No test
reaches github.com or api.githubcopilot.com, and none starts a real sign-in:
every run points FERRY_COPILOT_GITHUB_URL / FERRY_COPILOT_GITHUB_API at the
stub and HOME / FERRY_COPILOT_DIR at a temp dir.

  1. front/ferry_copilot_auth.py, the token engine: device-code sign-in,
     GitHub token -> Copilot token exchange, refresh ahead of refresh_in,
     refresh after an upstream 401, the model list, import of a token another
     Copilot client already saved, 0600 files, and status/CLI output that
     never carries a token.
  2. install_copilot_auth_hook() in front/ferry_front.py: litellm's own
     github_copilot Authenticator reads ferry's engine and never falls back to
     its in-server device-code login.
  3. The real front (front/ferry_front.py under ferry's litellm venv) serving
     a github_copilot/ lane: streamed OpenAI /v1/chat/completions and streamed
     Anthropic /v1/messages, plus a fast 401 when nobody signed in.

Layers 2 (real Authenticator half) and 3 need litellm. This file re-execs
itself under ferry's litellm venv when that exists, and skips LOUDLY only
when it does not.
"""
import os
import sys

LITELLM_PYTHON = os.path.expanduser("~/.local/share/uv/tools/litellm/bin/python")
_REEXEC_FLAG = "FERRY_COPILOT_TEST_REEXEC"

import importlib.util  # noqa: E402

if importlib.util.find_spec("litellm") is None:
    if os.path.exists(LITELLM_PYTHON) and not os.environ.get(_REEXEC_FLAG):
        env = dict(os.environ)
        env[_REEXEC_FLAG] = "1"
        os.execve(LITELLM_PYTHON, [LITELLM_PYTHON, os.path.abspath(__file__)]
                  + sys.argv[1:], env)

import io  # noqa: E402
import json  # noqa: E402
import shutil  # noqa: E402
import socket  # noqa: E402
import stat  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import unittest  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FRONT = os.path.join(REPO, "front")
sys.path.insert(0, FRONT)

HAVE_LITELLM = importlib.util.find_spec("litellm") is not None
LITELLM_SKIP = ("SKIPPED LOUDLY: litellm is not importable and %s does not exist, "
                "so the litellm half of the Copilot provider did NOT run" % LITELLM_PYTHON)

GH_TOKEN = "ghu_stubGithubOauthToken000"
CP_TOKEN = "tid=stub;exp=9;sku=copilot_for_business;8kp=1:stubsig"


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class Stub:
    """GitHub + Copilot API on one localhost port, recording every request."""

    def __init__(self):
        self.requests = []
        self.exchanges = 0
        self.exchange_status = 200
        self.token_lifetime = 1500
        self.poll_script = ["authorization_pending", "slow_down", "ok"]
        self.chat_status = 200
        stub = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _body(self):
                n = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    return json.loads(raw or b"{}")
                except ValueError:
                    return {}

            def _json(self, code, obj):
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _sse(self, events):
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.end_headers()
                for line in events:
                    self.wfile.write(line.encode())
                    self.wfile.flush()

            def _record(self, body):
                stub.requests.append({"method": self.command, "path": self.path,
                                      "headers": {k.lower(): v for k, v in self.headers.items()},
                                      "body": body})

            def do_GET(self):
                self._record(None)
                if self.path == "/copilot_internal/v2/token":
                    stub.exchanges += 1
                    if stub.exchange_status != 200:
                        return self._json(stub.exchange_status, {"message": "Bad credentials"})
                    now = int(time.time())
                    return self._json(200, {
                        "token": CP_TOKEN + str(stub.exchanges),
                        "expires_at": now + stub.token_lifetime,
                        "refresh_in": stub.token_lifetime - 300 if stub.token_lifetime > 300 else 0,
                        "endpoints": {"api": stub.base},
                        "sku": "copilot_for_business_seat",
                        "chat_enabled": True,
                    })
                if self.path == "/user":
                    return self._json(200, {"login": "octocat"})
                if self.path == "/models":
                    return self._json(200, {"object": "list", "data": [
                        {"id": "gpt-4.1", "name": "GPT-4.1", "vendor": "Azure OpenAI",
                         "model_picker_enabled": True, "preview": False,
                         "capabilities": {"type": "chat", "family": "gpt-4.1",
                                          "limits": {"max_context_window_tokens": 128000}}},
                        {"id": "claude-sonnet-4.5", "name": "Claude Sonnet 4.5",
                         "vendor": "Anthropic", "model_picker_enabled": True, "preview": False,
                         "capabilities": {"type": "chat", "family": "claude-sonnet-4.5",
                                          "limits": {"max_context_window_tokens": 200000}}},
                        {"id": "text-embedding-3-small", "name": "Embedding", "vendor": "Azure OpenAI",
                         "model_picker_enabled": False, "preview": False,
                         "capabilities": {"type": "embeddings", "family": "text-embedding-3-small"}},
                    ]})
                return self._json(404, {"error": "no route " + self.path})

            def do_POST(self):
                body = self._body()
                self._record(body)
                if self.path == "/login/device/code":
                    return self._json(200, {"device_code": "dev-123", "user_code": "WDJB-MJHT",
                                            "verification_uri": "https://github.com/login/device",
                                            "expires_in": 900, "interval": 5})
                if self.path == "/login/oauth/access_token":
                    step = stub.poll_script.pop(0) if stub.poll_script else "ok"
                    if step == "ok":
                        return self._json(200, {"access_token": GH_TOKEN, "token_type": "bearer",
                                                "scope": "read:user"})
                    return self._json(200, {"error": step})
                if self.path == "/chat/completions":
                    if stub.chat_status != 200:
                        return self._json(stub.chat_status, {"error": {"message": "unauthorized"}})
                    model = body.get("model", "?")
                    if not body.get("stream"):
                        return self._json(200, {
                            "id": "c1", "object": "chat.completion", "created": 1, "model": model,
                            "choices": [{"index": 0, "finish_reason": "stop",
                                         "message": {"role": "assistant", "content": "hello from copilot"}}],
                            "usage": {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6}})
                    chunks = []
                    for piece in ("hello ", "from ", "copilot"):
                        chunks.append({"id": "c1", "object": "chat.completion.chunk", "created": 1,
                                       "model": model, "choices": [{"index": 0, "delta": {"content": piece},
                                                                    "finish_reason": None}]})
                    chunks.append({"id": "c1", "object": "chat.completion.chunk", "created": 1, "model": model,
                                   "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                                   "usage": {"prompt_tokens": 3, "completion_tokens": 3, "total_tokens": 6}})
                    return self._sse(["data: %s\n\n" % json.dumps(c) for c in chunks] + ["data: [DONE]\n\n"])
                if self.path == "/v1/messages":
                    model = body.get("model", "?")
                    ev = [
                        ("message_start", {"type": "message_start", "message": {
                            "id": "msg_1", "type": "message", "role": "assistant", "model": model,
                            "content": [], "stop_reason": None, "stop_sequence": None,
                            "usage": {"input_tokens": 3, "output_tokens": 1}}}),
                        ("content_block_start", {"type": "content_block_start", "index": 0,
                                                 "content_block": {"type": "text", "text": ""}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                 "delta": {"type": "text_delta", "text": "hello from "}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0,
                                                 "delta": {"type": "text_delta", "text": "copilot"}}),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        ("message_delta", {"type": "message_delta",
                                           "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                                           "usage": {"output_tokens": 3}}),
                        ("message_stop", {"type": "message_stop"}),
                    ]
                    return self._sse(["event: %s\ndata: %s\n\n" % (n, json.dumps(d)) for n, d in ev])
                return self._json(404, {"error": "no route " + self.path})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def paths(self):
        return [r["path"] for r in self.requests]


def stub_env(stub, cdir, home):
    return {"FERRY_COPILOT_DIR": cdir, "FERRY_COPILOT_GITHUB_URL": stub.base,
            "FERRY_COPILOT_GITHUB_API": stub.base, "HOME": home}


class EngineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="ferry-copilot-")
        self.cdir = os.path.join(self.tmp, "copilot")
        self.stub = Stub()
        self._saved = {k: os.environ.get(k) for k in stub_env(self.stub, "", "")}
        os.environ.update(stub_env(self.stub, self.cdir, self.tmp))
        import ferry_copilot_auth as A
        self.A = A

    def tearDown(self):
        for k, v in self._saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.stub.close()
        shutil.rmtree(self.tmp, True)

    def sign_in(self):
        os.makedirs(self.cdir, exist_ok=True)
        self.A.save_github_token(GH_TOKEN, self.cdir, login="octocat", source="test")


class TestDeviceLogin(EngineCase):
    def test_device_flow_polls_through_pending_and_slow_down(self):
        out = io.StringIO()
        sleeps = []
        login = self.A.device_login(self.cdir, out=out, sleep=sleeps.append)
        self.assertEqual(login, "octocat")
        text = out.getvalue()
        self.assertIn("WDJB-MJHT", text)
        self.assertIn("https://github.com/login/device", text)
        self.assertNotIn(GH_TOKEN, text)
        # interval 5 from the device-code reply; slow_down adds 5 (RFC 8628 3.5)
        self.assertEqual(sleeps, [5, 5, 10])
        with open(os.path.join(self.cdir, "github-token")) as f:
            self.assertEqual(f.read().strip(), GH_TOKEN)
        posts = [r for r in self.stub.requests if r["path"] == "/login/device/code"]
        self.assertEqual(posts[0]["body"]["client_id"], "Iv1.b507a08c87ecfe98")
        self.assertEqual(posts[0]["body"]["scope"], "read:user")

    def test_denied_device_flow_raises_and_saves_nothing(self):
        self.stub.poll_script = ["access_denied"]
        with self.assertRaises(self.A.CopilotAuthError):
            self.A.device_login(self.cdir, out=io.StringIO(), sleep=lambda s: None)
        self.assertFalse(os.path.exists(os.path.join(self.cdir, "github-token")))

    def test_files_are_owner_only(self):
        self.A.device_login(self.cdir, out=io.StringIO(), sleep=lambda s: None)
        self.A.ensure_copilot_token(self.cdir)
        self.assertEqual(stat.S_IMODE(os.stat(self.cdir).st_mode), 0o700)
        for name in ("github-token", "copilot-token.json"):
            mode = stat.S_IMODE(os.stat(os.path.join(self.cdir, name)).st_mode)
            self.assertEqual(mode, 0o600, name)


class TestExchangeAndRefresh(EngineCase):
    def test_not_signed_in_raises_without_network(self):
        with self.assertRaises(self.A.NotSignedIn) as cm:
            self.A.ensure_copilot_token(self.cdir)
        self.assertIn("ferry auth-copilot login", str(cm.exception))
        self.assertEqual(self.stub.requests, [])

    def test_exchange_sends_github_token_and_caches(self):
        self.sign_in()
        info = self.A.ensure_copilot_token(self.cdir)
        self.assertTrue(info["token"].startswith(CP_TOKEN))
        req = [r for r in self.stub.requests if r["path"] == "/copilot_internal/v2/token"][0]
        self.assertEqual(req["headers"]["authorization"], "token " + GH_TOKEN)
        self.A.ensure_copilot_token(self.cdir)
        self.assertEqual(self.stub.exchanges, 1, "a fresh token is reused, not re-exchanged")
        self.assertEqual(self.A.copilot_api_base(self.cdir), self.stub.base)

    def test_refreshes_ahead_of_refresh_in(self):
        self.sign_in()
        first = self.A.ensure_copilot_token(self.cdir)
        # refresh_in is 1200s; 1199s later still fresh, 1200s later (inside
        # the 60s margin) it refreshes.
        self.A.ensure_copilot_token(self.cdir, now=first["fetched_at"] + 1100)
        self.assertEqual(self.stub.exchanges, 1)
        again = self.A.ensure_copilot_token(self.cdir, now=first["fetched_at"] + 1150)
        self.assertEqual(self.stub.exchanges, 2)
        self.assertNotEqual(again["token"], first["token"])

    def test_refreshes_after_expiry_even_without_refresh_in(self):
        self.sign_in()
        self.stub.token_lifetime = 100
        first = self.A.ensure_copilot_token(self.cdir)
        self.A.ensure_copilot_token(self.cdir, now=first["expires_at"] - 10)
        self.assertEqual(self.stub.exchanges, 2)

    def test_invalidate_forces_next_exchange(self):
        self.sign_in()
        self.A.ensure_copilot_token(self.cdir)
        self.A.invalidate(self.cdir)
        self.A.ensure_copilot_token(self.cdir)
        self.assertEqual(self.stub.exchanges, 2)

    def test_rejected_github_token_is_an_auth_error(self):
        self.sign_in()
        self.stub.exchange_status = 401
        with self.assertRaises(self.A.CopilotAuthError) as cm:
            self.A.ensure_copilot_token(self.cdir)
        self.assertEqual(cm.exception.status, 401)
        self.assertNotIn(GH_TOKEN, str(cm.exception))

    def test_no_seat_403_is_an_auth_error(self):
        self.sign_in()
        self.stub.exchange_status = 403
        with self.assertRaises(self.A.CopilotAuthError) as cm:
            self.A.ensure_copilot_token(self.cdir)
        self.assertEqual(cm.exception.status, 403)


class TestModelsStatusImport(EngineCase):
    def test_models_lists_chat_models_with_copilot_headers(self):
        self.sign_in()
        models = self.A.list_models(self.cdir)
        ids = [m["id"] for m in models]
        self.assertEqual(ids, ["gpt-4.1", "claude-sonnet-4.5"], "chat models only by default")
        everything = [m["id"] for m in self.A.list_models(self.cdir, include_all=True)]
        self.assertIn("text-embedding-3-small", everything)
        req = [r for r in self.stub.requests if r["path"] == "/models"][0]
        self.assertTrue(req["headers"]["authorization"].startswith("Bearer " + CP_TOKEN))
        self.assertEqual(req["headers"]["copilot-integration-id"], "vscode-chat")

    def test_status_signed_out(self):
        st = self.A.status(self.cdir)
        self.assertFalse(st["signed_in"])
        self.assertEqual(self.stub.requests, [], "status never calls the network")

    def test_status_signed_in_carries_no_secret(self):
        self.sign_in()
        self.A.ensure_copilot_token(self.cdir)
        st = self.A.status(self.cdir)
        self.assertTrue(st["signed_in"])
        self.assertEqual(st["login"], "octocat")
        self.assertTrue(st["copilot_token_valid"])
        blob = json.dumps(st)
        self.assertNotIn(GH_TOKEN, blob)
        self.assertNotIn(CP_TOKEN, blob)

    def test_import_from_an_existing_copilot_client(self):
        apps = os.path.join(self.tmp, ".config", "github-copilot", "apps.json")
        os.makedirs(os.path.dirname(apps))
        with open(apps, "w") as f:
            json.dump({"github.com:Iv1.b507a08c87ecfe98": {"user": "octocat", "oauth_token": GH_TOKEN,
                                                            "githubAppId": "Iv1.b507a08c87ecfe98"}}, f)
        src = self.A.import_token(self.cdir)
        self.assertEqual(src, apps)
        st = self.A.status(self.cdir)
        self.assertTrue(st["signed_in"])
        self.assertEqual(st["login"], "octocat")

    def test_import_with_nothing_to_import(self):
        with self.assertRaises(self.A.NotSignedIn):
            self.A.import_token(self.cdir)

    def test_logout_removes_tokens(self):
        self.sign_in()
        self.A.ensure_copilot_token(self.cdir)
        self.A.logout(self.cdir)
        self.assertFalse(self.A.status(self.cdir)["signed_in"])
        self.assertEqual(sorted(os.listdir(self.cdir)), [])


class TestEngineCli(EngineCase):
    def run_cli(self, *args):
        env = dict(os.environ)
        return subprocess.run([sys.executable, os.path.join(FRONT, "ferry_copilot_auth.py"), *args],
                              env=env, capture_output=True, text=True, timeout=60)

    def test_status_json_and_models_never_print_tokens(self):
        self.sign_in()
        p = self.run_cli("status", "--json")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(json.loads(p.stdout)["signed_in"])
        m = self.run_cli("models")
        self.assertEqual(m.returncode, 0, m.stderr)
        self.assertIn("claude-sonnet-4.5", m.stdout)
        r = self.run_cli("refresh")
        self.assertEqual(r.returncode, 0, r.stderr)
        for proc in (p, m, r):
            self.assertNotIn(GH_TOKEN, proc.stdout + proc.stderr)
            self.assertNotIn(CP_TOKEN, proc.stdout + proc.stderr)

    def test_signed_out_cli_exits_nonzero_with_the_fix(self):
        p = self.run_cli("models")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("ferry auth-copilot login", p.stderr)
        s = self.run_cli("status")
        self.assertEqual(s.returncode, 2, "status exits 2 when signed out (scriptable)")
        self.assertIn("not signed in", s.stdout)


class _FakeAuthenticator:
    """Shape of litellm's github_copilot Authenticator (1.99.0)."""

    def __init__(self):
        self._ensure_token_dir()

    def _ensure_token_dir(self):
        raise AssertionError("litellm's token dir must not be created")

    def _login(self):
        raise AssertionError("litellm's in-server device-code login must never run")

    def get_access_token(self):
        return self._login()

    def get_api_key(self):
        return self.get_access_token()

    def get_api_base(self):
        return None


class _FakeErrors:
    class GetAccessTokenError(Exception):
        def __init__(self, message, status_code):
            super().__init__(message)
            self.status_code = status_code

    class GetAPIKeyError(GetAccessTokenError):
        pass


class TestHookOnFakeAuthenticator(EngineCase):
    def setUp(self):
        super().setUp()
        import ferry_front as FF
        self.FF = FF
        self.cls = type("Auth", (_FakeAuthenticator,), {})
        FF.install_copilot_auth_hook(self.cls, errors=_FakeErrors)

    def test_signed_out_raises_401_and_never_logs_in(self):
        a = self.cls()
        with self.assertRaises(_FakeErrors.GetAPIKeyError) as cm:
            a.get_api_key()
        self.assertEqual(cm.exception.status_code, 401)
        self.assertIn("ferry auth-copilot login", str(cm.exception))
        with self.assertRaises(_FakeErrors.GetAccessTokenError):
            a.get_access_token()
        self.assertEqual(self.stub.requests, [])

    def test_signed_in_reads_ferry_engine(self):
        self.sign_in()
        a = self.cls()
        self.assertTrue(a.get_api_key().startswith(CP_TOKEN))
        self.assertEqual(a.get_api_base(), self.stub.base)
        self.assertEqual(a.get_access_token(), GH_TOKEN)

    def test_install_is_idempotent(self):
        first = self.cls.get_api_key
        self.FF.install_copilot_auth_hook(self.cls, errors=_FakeErrors)
        self.assertIs(self.cls.get_api_key, first)

    def test_upstream_401_invalidates_cached_token(self):
        self.sign_in()
        self.A.ensure_copilot_token(self.cdir)

        class Cfg:
            def get_error_class(self, error_message, status_code, headers):
                return ("err", status_code)

        self.FF.install_copilot_auth_hook(self.cls, errors=_FakeErrors, config_classes=[Cfg])
        Cfg().get_error_class("unauthorized", 401, {})
        self.cls().get_api_key()
        self.assertEqual(self.stub.exchanges, 2)
        Cfg().get_error_class("rate", 429, {})
        self.cls().get_api_key()
        self.assertEqual(self.stub.exchanges, 2, "only a 401 drops the token")


@unittest.skipUnless(HAVE_LITELLM, LITELLM_SKIP)
class TestHookOnRealAuthenticator(EngineCase):
    def test_real_litellm_authenticator_uses_ferry_and_never_logs_in(self):
        import ferry_front as FF
        from litellm.llms.github_copilot import authenticator as la
        from litellm.llms.github_copilot.common_utils import GetAPIKeyError
        FF.install_copilot_auth_hook()
        la.Authenticator._login = lambda self: (_ for _ in ()).throw(
            AssertionError("in-server device-code login ran"))
        a = la.Authenticator()
        with self.assertRaises(GetAPIKeyError):
            a.get_api_key()
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".config", "litellm")),
                         "litellm's own token dir was created")
        self.sign_in()
        self.assertTrue(a.get_api_key().startswith(CP_TOKEN))
        self.assertEqual(a.get_api_base(), self.stub.base)


LANE_CONFIG = """\
model_list:
  - model_name: copilot-gpt
    litellm_params:
      model: github_copilot/gpt-4.1
    model_info:
      public: true
  - model_name: copilot-sonnet
    litellm_params:
      model: github_copilot/claude-sonnet-4.5
    model_info:
      public: true
litellm_settings:
  drop_params: true
router_settings:
  # A 401 cools a lone deployment down (litellm's router, not ferry); off here
  # so one test's 401 cannot turn the next test's request into a 429.
  disable_cooldowns: true
general_settings:
  master_key: sk-copilot-test-master
"""


@unittest.skipUnless(HAVE_LITELLM, LITELLM_SKIP)
class TestLiveFront(unittest.TestCase):
    """The real front door, under the venv python, on a github_copilot/ lane."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="ferry-copilot-front-")
        cls.cdir = os.path.join(cls.tmp, "copilot")
        cls.stub = Stub()
        cfg = os.path.join(cls.tmp, "litellm.yaml")
        with open(cfg, "w") as f:
            f.write(LANE_CONFIG)
        cls.port = free_port()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_COPILOT", "LITELLM_MASTER"))}
        env.update(stub_env(cls.stub, cls.cdir, cls.tmp))
        env.update({"LITELLM_LOCAL_MODEL_COST_MAP": "True", "FERRY_EVENTS": "0",
                    "LITELLM_LOG": "ERROR", "PYTHONPATH": FRONT,
                    "FERRY_KEYS_FILE": os.path.join(cls.tmp, "keys.json"),
                    "FERRY_KEYS_DB": os.path.join(cls.tmp, "keys.sqlite")})
        cls.log = open(os.path.join(cls.tmp, "front.log"), "w")
        cls.proc = subprocess.Popen([sys.executable, os.path.join(FRONT, "ferry_front.py"),
                                     "--config", cfg, "--port", str(cls.port), "--host", "127.0.0.1"],
                                    env=env, stdout=cls.log, stderr=subprocess.STDOUT, cwd=FRONT)
        deadline = time.time() + 120
        while time.time() < deadline:
            if cls.proc.poll() is not None:
                break
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/health/liveliness" % cls.port, timeout=2)
                return
            except Exception:
                time.sleep(0.5)
        cls.tearDownClass()
        raise RuntimeError("front did not come up; log:\n" + cls.front_log())

    @classmethod
    def front_log(cls):
        try:
            with open(os.path.join(cls.tmp, "front.log")) as f:
                return f.read()[-4000:]
        except OSError:
            return ""

    @classmethod
    def tearDownClass(cls):
        if cls.proc.poll() is None:
            cls.proc.terminate()
            try:
                cls.proc.wait(10)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
        cls.log.close()
        cls.stub.close()
        shutil.rmtree(cls.tmp, True)

    def setUp(self):
        import ferry_copilot_auth as A
        self.A = A
        os.environ["FERRY_COPILOT_DIR"] = self.cdir
        os.environ["FERRY_COPILOT_GITHUB_API"] = self.stub.base
        if os.path.isdir(self.cdir):
            A.logout(self.cdir)
        self.stub.requests.clear()

    def post(self, path, body, timeout=30):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path),
                                     data=json.dumps(body).encode(), method="POST",
                                     headers={"content-type": "application/json",
                                              "authorization": "Bearer sk-copilot-test-master",
                                              "x-api-key": "sk-copilot-test-master",
                                              "anthropic-version": "2023-06-01"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def sign_in(self):
        os.makedirs(self.cdir, exist_ok=True)
        self.A.save_github_token(GH_TOKEN, self.cdir, login="octocat", source="test")

    def upstream(self, path):
        return [r for r in self.stub.requests if r["path"] == path]

    def test_signed_out_is_a_fast_401_and_no_sign_in_starts(self):
        t0 = time.time()
        code, body = self.post("/v1/chat/completions",
                               {"model": "copilot-gpt", "messages": [{"role": "user", "content": "hi"}]})
        self.assertLess(time.time() - t0, 20, "a signed-out lane must not block on a device-code poll")
        self.assertEqual(code, 401, body)
        self.assertIn("ferry auth-copilot login", body)
        self.assertEqual(self.upstream("/login/device/code"), [], "the server started a sign-in")
        self.assertNotIn("enter code", self.front_log())

    def test_openai_chat_streams_through_copilot(self):
        self.sign_in()
        code, body = self.post("/v1/chat/completions", {
            "model": "copilot-gpt", "stream": True,
            "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(code, 200, body + self.front_log())
        text = "".join(json.loads(l[6:])["choices"][0]["delta"].get("content") or ""
                       for l in body.splitlines()
                       if l.startswith("data: ") and l != "data: [DONE]" and json.loads(l[6:]).get("choices"))
        self.assertEqual(text, "hello from copilot")
        up = self.upstream("/chat/completions")
        self.assertEqual(len(up), 1)
        self.assertEqual(up[0]["body"]["model"], "gpt-4.1")
        self.assertTrue(up[0]["body"]["stream"])
        self.assertTrue(up[0]["headers"]["authorization"].startswith("Bearer " + CP_TOKEN))
        self.assertEqual(up[0]["headers"]["copilot-integration-id"], "vscode-chat")
        self.assertEqual(len(self.upstream("/copilot_internal/v2/token")), 1)

    def test_anthropic_messages_streams_through_copilot(self):
        self.sign_in()
        code, body = self.post("/v1/messages", {
            "model": "copilot-sonnet", "stream": True, "max_tokens": 64,
            "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(code, 200, body + self.front_log())
        events = [l[7:] for l in body.splitlines() if l.startswith("event: ")]
        self.assertIn("message_start", events)
        self.assertIn("message_stop", events)
        text = "".join(json.loads(l[6:]).get("delta", {}).get("text", "")
                       for l in body.splitlines() if l.startswith("data: ")
                       and json.loads(l[6:]).get("type") == "content_block_delta")
        self.assertEqual(text, "hello from copilot")
        up = self.upstream("/v1/messages") + self.upstream("/chat/completions")
        self.assertEqual(len(up), 1, [r["path"] for r in self.stub.requests])
        self.assertEqual(up[0]["body"]["model"], "claude-sonnet-4.5")
        self.assertTrue(up[0]["headers"]["authorization"].startswith("Bearer " + CP_TOKEN))

    def test_lanes_survive_a_signed_out_startup(self):
        # setUpClass started the front with no token at all. litellm resolves
        # the provider when it creates each deployment; a raise there would
        # have dropped both lanes until a reload. Signing in afterwards must
        # be enough.
        self.sign_in()
        code, body = self.post("/v1/chat/completions", {
            "model": "copilot-gpt", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(code, 200, body)
        self.assertNotIn("Error creating deployment", self.front_log())

    def test_upstream_401_drops_the_copilot_token(self):
        self.sign_in()
        self.stub.chat_status = 401
        try:
            code, _ = self.post("/v1/chat/completions", {
                "model": "copilot-gpt", "messages": [{"role": "user", "content": "hi"}]})
            self.assertEqual(code, 401)
            # litellm's failure callbacks run after the response; wait for the
            # effect itself (the cached token file going away), bounded.
            token_file = os.path.join(self.cdir, "copilot-token.json")
            deadline = time.time() + 10
            while os.path.exists(token_file) and time.time() < deadline:
                time.sleep(0.1)
            self.assertFalse(os.path.exists(token_file), "an upstream 401 left the Copilot token cached")
        finally:
            self.stub.chat_status = 200
        before = len(self.upstream("/copilot_internal/v2/token"))
        code, body = self.post("/v1/chat/completions", {
            "model": "copilot-gpt", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(code, 200, body)
        self.assertEqual(len(self.upstream("/copilot_internal/v2/token")), before + 1,
                         "the next request after an upstream 401 re-exchanges")

    def test_openai_chat_non_streaming(self):
        self.sign_in()
        code, body = self.post("/v1/chat/completions", {
            "model": "copilot-gpt", "messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(code, 200, body)
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "hello from copilot")


if __name__ == "__main__":
    unittest.main(verbosity=2)

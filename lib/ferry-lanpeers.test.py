#!/usr/bin/env python3
"""Keyed LAN peers for the local model (issue #16), at the front door.

Run:  python3 lib/ferry-lanpeers.test.py

With ~/.config/ferry/lan.json (FERRY_LAN_FILE here) absent, nothing changes:
any peer may call bare, as before. With {"peers": "keyed", "allow": [...]}
every caller that is not provably loopback must come from an allowed address
AND present a valid device key; a key's `sources` narrow that further, and
local-lane requests from peers are capped in flight across workers.

Every test uses temp FERRY_KEYS_FILE / FERRY_KEYS_DB / FERRY_LAN_FILE paths,
drives LaneCatalogueFilter directly with a recording upstream, never imports
litellm and never binds a port. Addresses are RFC 5737 examples only.
"""
import asyncio
import contextlib
import time
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "front"))

import ferry_front as FF  # noqa: E402
import ferry_keys as K  # noqa: E402
import ferry_keys_usage as U  # noqa: E402

MASTER = "sk-test-master"
LOOPBACK = ("127.0.0.1", 50000)
PEER = ("192.0.2.10", 50000)          # inside the allowlist
PEER2 = ("192.0.2.11", 50000)         # inside the allowlist, not in a key's sources
OUTSIDE = ("203.0.113.5", 50000)      # outside the allowlist
OVERLAY = ("198.51.100.7", 50000)     # another subnet, like an overlay network
ALLOW = ["192.0.2.0/24"]
INFO = "/v1/ferry/info"

USAGE_BODY = json.dumps({"id": "x", "choices": [],
                         "usage": {"prompt_tokens": 7, "completion_tokens": 5}}).encode()


class Upstream:
    """Stands in for litellm: records what it was handed, answers 200 JSON.

    With `hold` set, only the FIRST call blocks (after setting `entered`)
    until `release` is set; every later call answers at once, so a front that
    does not cap anything fails the test instead of hanging it. With `boom`,
    the first call raises after reading the body."""

    def __init__(self, hold=False, boom=False):
        self.calls = 0
        self.scope = None
        self.hold = hold
        self.boom = boom
        self.entered = None
        self.release = None

    async def __call__(self, scope, receive, send):
        self.calls += 1
        first = self.calls == 1
        self.scope = scope
        if scope.get("type") == "websocket":
            await send({"type": "websocket.accept"})
            return
        while True:
            msg = await receive()
            if not msg.get("more_body"):
                break
        if first and self.boom:
            raise RuntimeError("upstream fell over")
        if first and self.hold:
            self.entered.set()
            await self.release.wait()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": USAGE_BODY,
                    "more_body": False})


def make_scope(path, headers=(), method="POST", client=PEER, scope_type="http"):
    return {"type": scope_type, "path": path, "method": method, "client": client,
            "headers": [(k.encode(), v.encode()) for k, v in headers],
            "query_string": b""}


async def run(mw, scope, body=b"{}"):
    sent = []

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    await mw(scope, receive, send)
    return sent


def drive(mw, path, headers=(), body=b"{}", method="POST", client=PEER,
          scope_type="http"):
    scope = make_scope(path, headers, method, client, scope_type)
    sent = asyncio.run(run(mw, scope, body))
    return scope, sent


def reply(sent):
    """(status, {header: value}, parsed body) of the first response in `sent`."""
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    headers = {bytes(k).lower(): bytes(v) for k, v in start.get("headers", [])}
    try:
        doc = json.loads(body)
    except ValueError:
        doc = None
    return start["status"], headers, doc


def bearer(token):
    return [("authorization", "Bearer " + token)]


def chat(model):
    return json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}]}).encode()


def code_of(doc):
    return ((doc or {}).get("error") or {}).get("code")


class LanCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ferry-lanpeers-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.keys = os.path.join(self.dir, "keys.json")
        self.db = os.path.join(self.dir, "keys-usage.sqlite")
        self.lan = os.path.join(self.dir, "lan.json")
        env = {"FERRY_KEYS_FILE": self.keys, "FERRY_KEYS_DB": self.db,
               "FERRY_LAN_FILE": self.lan, "LITELLM_MASTER_KEY": MASTER,
               "FERRY_EVENTS": "0", "FERRY_STRIP_HEADERS": "0"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        for var in ("FERRY_LOCAL_WINDOW", "FERRY_LOCAL_PEER_CAP"):
            os.environ.pop(var, None)
        FF._KEY_CACHE = None
        FF._KEY_WARNED.clear()
        # Guarded: these exist only once the feature does, and the RED run
        # must fail by assertion, not by AttributeError in setUp.
        if hasattr(FF, "_LAN_CACHE"):
            FF._LAN_CACHE = None
        if hasattr(FF, "_LAN_WARNED"):
            FF._LAN_WARNED.clear()
        FF._USAGES.clear()
        self.app = Upstream()

    def mw(self):
        return FF.LaneCatalogueFilter(self.app, frozenset())

    def policy(self, allow=ALLOW, **extra):
        doc = {"peers": "keyed", "allow": allow}
        doc.update(extra)
        self.write_lan(json.dumps(doc))

    def write_lan(self, text):
        with open(self.lan, "w") as fh:
            fh.write(text)
        st = os.stat(self.lan)
        os.utime(self.lan, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    def mint(self, name="laptop", **fields):
        """A throwaway key; extra fields are written into keys.json by hand so
        a store without them still loads (and ignores them)."""
        token = K.add(name)[1]
        if fields:
            with open(self.keys) as fh:
                doc = json.load(fh)
            K.find(doc, name).update(fields)
            with open(self.keys, "w") as fh:
                json.dump(doc, fh)
            st = os.stat(self.keys)
            os.utime(self.keys, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        return token

    def status(self, path="/v1/chat/completions", headers=(), client=PEER,
               body=None, method="POST"):
        if body is None:
            body = chat("flash") if method == "POST" else b""
        _, sent = drive(self.mw(), path, headers, body, method, client)
        return reply(sent)


class TestPolicyOn(LanCase):
    def test_peer_outside_allow_is_refused(self):
        self.policy()
        token = self.mint()
        for headers in ((), bearer(token), bearer(MASTER)):
            with self.subTest(headers=headers):
                status, _, doc = self.status(headers=headers, client=OUTSIDE)
                self.assertEqual(status, 403)
                self.assertEqual(code_of(doc), "peer_not_allowed")
        self.assertEqual(self.app.calls, 0)

    def test_allowlisted_bare_needs_a_device_key(self):
        self.policy()
        status, _, doc = self.status(client=PEER)
        self.assertEqual(status, 401)
        self.assertEqual(code_of(doc), "device_key_required")
        self.assertEqual(self.app.calls, 0)

    def test_allowlisted_master_or_foreign_credential_needs_a_device_key(self):
        self.policy()
        for headers in (bearer(MASTER), bearer("sk-something-else")):
            with self.subTest(headers=headers):
                status, _, doc = self.status(headers=headers, client=PEER)
                self.assertEqual(status, 401)
                self.assertEqual(code_of(doc), "device_key_required")
        self.assertEqual(self.app.calls, 0)

    def test_allowlisted_wrong_key_is_401(self):
        self.policy()
        self.mint()
        status, _, _ = self.status(headers=bearer("fk-nobody-" + "a" * 32))
        self.assertEqual(status, 401)
        self.assertEqual(self.app.calls, 0)

    def test_allowlisted_valid_key_reaches_upstream(self):
        self.policy()
        token = self.mint()
        status, _, _ = self.status(headers=bearer(token))
        self.assertEqual(status, 200)
        self.assertEqual(self.app.calls, 1)

    def test_single_address_allow_entry(self):
        self.policy(allow=["192.0.2.10"])
        token = self.mint()
        self.assertEqual(self.status(headers=bearer(token), client=PEER)[0], 200)
        self.assertEqual(self.status(headers=bearer(token), client=PEER2)[0], 403)

    def test_ipv4_mapped_peer_counts_as_ipv4(self):
        self.policy()
        token = self.mint()
        mapped = ("::ffff:192.0.2.10", 50000)
        self.assertEqual(self.status(headers=bearer(token), client=mapped)[0], 200)

    def test_missing_client_is_refused(self):
        self.policy()
        token = self.mint()
        scope = make_scope("/v1/chat/completions", bearer(token))
        scope["client"] = None
        status, _, doc = reply(asyncio.run(run(self.mw(), scope, chat("flash"))))
        self.assertEqual(status, 403)
        self.assertEqual(code_of(doc), "peer_not_allowed")

    def test_key_sources_refuse_another_allowlisted_peer(self):
        self.policy()
        token = self.mint(sources=["192.0.2.10"])
        self.assertEqual(self.status(headers=bearer(token), client=PEER)[0], 200)
        status, _, doc = self.status(headers=bearer(token), client=PEER2)
        self.assertEqual(status, 403)
        self.assertEqual(code_of(doc), "peer_not_allowed")
        self.assertEqual(self.app.calls, 1)

    def test_overlay_peer_with_a_valid_key_is_refused(self):
        self.policy()
        token = self.mint()
        status, _, doc = self.status(headers=bearer(token), client=OVERLAY)
        self.assertEqual(status, 403)
        self.assertEqual(code_of(doc), "peer_not_allowed")
        self.assertEqual(self.app.calls, 0)

    def test_proxied_loopback_is_not_loopback(self):
        self.policy()
        for header in ("x-forwarded-for", "forwarded", "x-real-ip",
                       "tailscale-user-login"):
            with self.subTest(header=header):
                status, _, doc = self.status(headers=[(header, "203.0.113.9")],
                                             client=LOOPBACK)
                self.assertEqual(status, 403)
                self.assertEqual(code_of(doc), "peer_not_allowed")
        self.assertEqual(self.app.calls, 0)

    def test_anthropic_path_gets_the_anthropic_error_shape(self):
        self.policy()
        status, _, doc = self.status("/v1/messages", client=PEER)
        self.assertEqual(status, 401)
        self.assertEqual(doc["type"], "error")
        self.assertEqual(doc["error"]["type"], "authentication_error")

    def test_websocket_from_a_peer_is_closed_before_accept(self):
        self.policy()
        scope = make_scope("/v1/realtime", (), "GET", PEER, "websocket")
        sent = asyncio.run(run(self.mw(), scope))
        self.assertEqual(sent, [{"type": "websocket.close", "code": 1008}])
        self.assertEqual(self.app.calls, 0)

    def test_control_plane_is_gated_too(self):
        self.policy()
        status, _, doc = self.status("/v1/ferry/fleet", method="GET", client=PEER,
                                     headers=bearer(MASTER))
        self.assertEqual(status, 401)
        self.assertEqual(code_of(doc), "device_key_required")

    def test_policy_edit_is_seen_on_the_next_request(self):
        self.policy(allow=["198.51.100.0/24"])
        token = self.mint()
        mw = self.mw()
        _, sent = drive(mw, "/v1/chat/completions", bearer(token), chat("flash"))
        self.assertEqual(reply(sent)[0], 403)
        self.policy(allow=ALLOW)
        _, sent = drive(mw, "/v1/chat/completions", bearer(token), chat("flash"))
        self.assertEqual(reply(sent)[0], 200)


class TestLoopbackAndDefaultOff(LanCase):
    """Controls: these hold on the base commit too."""

    def test_loopback_bare_passes_with_policy_on(self):
        self.policy()
        self.assertEqual(self.status(client=LOOPBACK)[0], 200)
        self.assertEqual(self.app.calls, 1)

    def test_loopback_bare_passes_with_policy_off(self):
        self.assertEqual(self.status(client=LOOPBACK)[0], 200)
        self.assertEqual(self.app.calls, 1)

    def test_policy_absent_any_peer_bare_passes(self):
        for client in (PEER, OUTSIDE, OVERLAY):
            with self.subTest(client=client):
                self.assertEqual(self.status(client=client)[0], 200)
        self.assertEqual(self.app.calls, 3)
        self.assertFalse(os.path.exists(self.db))

    def test_policy_absent_master_peer_passes(self):
        self.assertEqual(self.status(headers=bearer(MASTER), client=OUTSIDE)[0], 200)


class TestCorruptPolicy(LanCase):
    def check_fails_closed(self, text):
        self.write_lan(text)
        if not hasattr(self, "token"):
            self.token = self.mint()
        token = self.token
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            for headers in ((), bearer(token)):
                status, _, doc = self.status(headers=headers, client=PEER)
                self.assertEqual(status, 403)
                self.assertIn("lan.json", doc["error"]["message"])
            self.assertEqual(self.status(client=LOOPBACK)[0], 200)
        self.assertEqual(err.getvalue().count("ferry-front: lan peers:"), 1)
        self.assertEqual(self.app.calls, 1)

    def test_corrupt_json(self):
        self.check_fails_closed("{corrupt")

    def test_wrong_shape(self):
        for text in ('["keyed"]', '{"peers": "keyed"}', '{"peers": "open", "allow": []}',
                     '{"peers": "keyed", "allow": ["not-an-ip"]}',
                     '{"peers": "keyed", "allow": "192.0.2.0/24"}',
                     '{"peers": "keyed", "allow": [], "peer_local_inflight": 0}',
                     '{"peers": "keyed", "allow": [], "peer_local_inflight": true}'):
            with self.subTest(text=text):
                if hasattr(FF, "_LAN_WARNED"):
                    FF._LAN_WARNED.clear()
                self.app.calls = 0
                self.check_fails_closed(text)

    def test_unreadable_file(self):
        os.mkdir(self.lan)   # a directory: stat works, open fails
        self.assertEqual(self.status(client=PEER)[0], 403)
        self.assertEqual(self.status(client=LOOPBACK)[0], 200)

    def test_dangling_symlink_fails_closed(self):
        # A symlink to nothing is a broken policy, not "off".
        os.symlink(os.path.join(self.dir, "gone.json"), self.lan)
        self.assertEqual(self.status(client=PEER)[0], 403)
        self.assertEqual(self.status(client=LOOPBACK)[0], 200)

    def test_absent_file_is_off_control(self):
        # Control for the symlink test: no file at all is policy off.
        self.assertEqual(self.status(client=PEER)[0], 200)


class TestInfo(LanCase):
    def info(self, headers=(), client=PEER, method="GET"):
        _, sent = drive(self.mw(), INFO, headers, b"", method, client)
        return reply(sent)

    def test_loopback_gets_the_window(self):
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
            status, _, doc = self.info(client=LOOPBACK)
        self.assertEqual(status, 200)
        self.assertEqual(doc, {"models": {"local-orch": {"window": 65536},
                                          "local-sub": {"window": 65536}}})
        self.assertEqual(self.app.calls, 0)

    def test_loopback_with_policy_on(self):
        self.policy()
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
            status, _, doc = self.info(client=LOOPBACK)
        self.assertEqual(status, 200)
        self.assertEqual(doc["models"]["local-orch"]["window"], 65536)

    def test_valid_key_off_box(self):
        token = self.mint()
        for on in (False, True):
            with self.subTest(policy=on):
                if on:
                    self.policy()
                with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
                    status, _, doc = self.info(bearer(token))
                self.assertEqual(status, 200)
                self.assertEqual(doc["models"]["local-sub"], {"window": 65536})
        self.assertEqual(self.app.calls, 0)

    def test_master_off_box_with_policy_off(self):
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
            self.assertEqual(self.info(bearer(MASTER), client=OUTSIDE)[0], 200)

    def test_master_off_box_with_policy_on_needs_a_device_key(self):
        # Item 2b wins over item 5: with lan.json on, a non-loopback master is
        # refused by the gate before the info route runs.
        self.policy()
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
            status, _, doc = self.info(bearer(MASTER), client=PEER)
        self.assertEqual(status, 401)
        self.assertEqual(code_of(doc), "device_key_required")

    def test_off_box_without_a_key_is_401(self):
        for on in (False, True):
            with self.subTest(policy=on):
                if on:
                    self.policy()
                with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
                    self.assertEqual(self.info(client=PEER)[0], 401)
        self.assertEqual(self.app.calls, 0)

    def test_keyless_door_answers_bare_off_box(self):
        # No master key and no lan.json: the rest of the door serves a bare
        # caller, so the info route does too (a keyless LAN pilot can size
        # its requests).
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536",
                                          "LITELLM_MASTER_KEY": ""}):
            status, _, doc = self.info(client=OUTSIDE)
            self.assertEqual(status, 200)
            self.assertEqual(doc["models"]["local-orch"], {"window": 65536})
            self.assertEqual(self.info(bearer("sk-other"), client=OUTSIDE)[0], 200)
        self.assertEqual(self.app.calls, 0)

    def test_keyless_door_with_policy_on_still_needs_a_key(self):
        self.policy()
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536",
                                          "LITELLM_MASTER_KEY": ""}):
            self.assertEqual(self.info(client=PEER)[0], 401)
            self.assertEqual(self.info(client=OUTSIDE)[0], 403)
        self.assertEqual(self.app.calls, 0)

    def test_proxied_loopback_needs_a_key(self):
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
            status, _, _ = self.info([("x-forwarded-for", "203.0.113.9")], LOOPBACK)
        self.assertEqual(status, 401)

    def test_no_window_means_no_models(self):
        token = self.mint()
        for value in (None, "", "abc", "0", "-5"):
            with self.subTest(value=value):
                env = {} if value is None else {"FERRY_LOCAL_WINDOW": value}
                with mock.patch.dict(os.environ, env):
                    status, _, doc = self.info(bearer(token))
                self.assertEqual(status, 200)
                self.assertEqual(doc, {"models": {}})

    def test_key_lanes_filter_the_models(self):
        token = self.mint(lanes=["local-sub", "flash"])
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
            status, _, doc = self.info(bearer(token))
        self.assertEqual(status, 200)
        self.assertEqual(list(doc["models"]), ["local-sub"])
        cloud = self.mint("cloudonly", lanes=["flash"])
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
            self.assertEqual(self.info(bearer(cloud))[2], {"models": {}})

    def test_cap_is_added_when_set(self):
        token = self.mint()
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536",
                                          "FERRY_LOCAL_PEER_CAP": "2"}):
            doc = self.info(bearer(token))[2]
        self.assertEqual(doc["models"]["local-orch"], {"window": 65536, "cap": 2})
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536",
                                          "FERRY_LOCAL_PEER_CAP": "zero"}):
            doc = self.info(bearer(token))[2]
        self.assertEqual(doc["models"]["local-orch"], {"window": 65536})

    def test_info_is_a_device_key_route_and_not_inference(self):
        self.assertTrue(FF.device_key_route_allowed("GET", INFO))
        self.assertFalse(FF.device_key_route_allowed("POST", INFO))
        self.assertFalse(FF.is_inference_path(INFO))

    def test_post_is_refused(self):
        with mock.patch.dict(os.environ, {"FERRY_LOCAL_WINDOW": "65536"}):
            self.assertEqual(self.info(client=LOOPBACK, method="POST")[0], 405)
        self.assertEqual(self.app.calls, 0)


class TestInflightCap(LanCase):
    def setUp(self):
        super().setUp()
        self.app = Upstream(hold=True)

    def rows(self):
        if not os.path.exists(self.db):
            return 0
        import sqlite3
        conn = sqlite3.connect(self.db)
        try:
            return conn.execute("SELECT COUNT(*) FROM inflight").fetchone()[0]
        except sqlite3.Error:
            return 0
        finally:
            conn.close()

    def concurrent(self, first, second):
        """Run `first` until upstream holds it, then `second` to completion,
        then let `first` finish. Returns (first sent, second sent)."""
        mw = self.mw()

        async def go():
            self.app.entered = asyncio.Event()
            self.app.release = asyncio.Event()
            one = asyncio.ensure_future(run(mw, first[0], first[1]))
            try:
                await asyncio.wait_for(self.app.entered.wait(), 10)
                two = await asyncio.wait_for(run(mw, second[0], second[1]), 10)
            finally:
                self.app.release.set()
            return await asyncio.wait_for(one, 10), two

        return asyncio.run(go())

    def req(self, token, model="local-orch", client=PEER):
        return make_scope("/v1/chat/completions", bearer(token) if token else (),
                          "POST", client), chat(model)

    def test_second_local_request_from_a_peer_is_429(self):
        self.policy(peer_local_inflight=1)
        a = self.mint("a")
        b = self.mint("b")
        one, two = self.concurrent(self.req(a), self.req(b, "local-sub", PEER2))
        self.assertEqual(reply(one)[0], 200)
        status, headers, doc = reply(two)
        self.assertEqual(status, 429)
        self.assertEqual(code_of(doc), "rate_limit_exceeded")
        self.assertIn(b"retry-after", headers)
        self.assertEqual(self.app.calls, 1)
        # Released once the first completed.
        self.assertEqual(self.rows(), 0)
        self.assertEqual(reply(drive(self.mw(), "/v1/chat/completions", bearer(b),
                                     chat("local-orch"))[1])[0], 200)

    def test_default_cap_is_two(self):
        self.policy()
        a = self.mint("a")
        one, two = self.concurrent(self.req(a), self.req(a))
        self.assertEqual(reply(two)[0], 200)
        self.assertEqual(reply(one)[0], 200)

    def test_loopback_is_not_capped(self):
        self.policy(peer_local_inflight=1)
        a = self.mint("a")
        one, two = self.concurrent(self.req(a), self.req(None, client=LOOPBACK))
        self.assertEqual(reply(two)[0], 200)
        self.assertEqual(reply(one)[0], 200)

    def test_cloud_lane_is_not_capped(self):
        self.policy(peer_local_inflight=1)
        a = self.mint("a")
        one, two = self.concurrent(self.req(a), self.req(a, "flash"))
        self.assertEqual(reply(two)[0], 200)
        self.assertEqual(reply(one)[0], 200)

    def test_key_concurrency_caps_below_the_peer_cap(self):
        self.policy(peer_local_inflight=4)
        a = self.mint("a", concurrency=1)
        b = self.mint("b")
        one, two = self.concurrent(self.req(a), self.req(a, "local-sub"))
        self.assertEqual(reply(two)[0], 429)
        self.app.calls = 0
        one, two = self.concurrent(self.req(a), self.req(b))
        self.assertEqual(reply(two)[0], 200)

    def test_key_concurrency_caps_any_lane(self):
        self.policy()
        a = self.mint("a", concurrency=1)
        one, two = self.concurrent(self.req(a, "flash"), self.req(a, "medium"))
        self.assertEqual(reply(two)[0], 429)
        self.assertEqual(reply(one)[0], 200)

    def test_slot_is_released_after_an_upstream_exception(self):
        self.policy(peer_local_inflight=1)
        self.app = Upstream(boom=True)
        a = self.mint("a")
        with self.assertRaises(RuntimeError):
            drive(self.mw(), "/v1/chat/completions", bearer(a), chat("local-orch"))
        self.assertEqual(self.rows(), 0)
        self.assertEqual(reply(drive(self.mw(), "/v1/chat/completions", bearer(a),
                                     chat("local-orch"))[1])[0], 200)

    def test_slot_is_released_when_the_client_goes_away(self):
        self.policy(peer_local_inflight=1)
        a = self.mint("a")
        mw = self.mw()

        async def go():
            self.app.entered = asyncio.Event()
            self.app.release = asyncio.Event()
            scope, body = self.req(a)
            task = asyncio.ensure_future(run(mw, scope, body))
            await asyncio.wait_for(self.app.entered.wait(), 10)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            # Let the shielded release job land.
            for _ in range(100):
                if self.rows() == 0:
                    break
                await asyncio.sleep(0.02)

        asyncio.run(go())
        self.assertEqual(self.rows(), 0)

    def test_cancel_while_the_insert_runs_leaves_no_row(self):
        # The client goes away while the acquire thread is still inserting.
        # The release must wait for that insert, or it deletes nothing and
        # the row holds the slot until the worker dies.
        self.policy(peer_local_inflight=1)
        a = self.mint("a")
        mw = self.mw()
        real = FF._inflight_acquire
        import threading
        started = threading.Event()

        def slow(*args, **kwargs):
            started.set()
            time.sleep(0.3)
            return real(*args, **kwargs)

        async def go():
            scope, body = self.req(a)
            task = asyncio.ensure_future(run(mw, scope, body))
            while not started.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.6)   # past the slow insert

        with mock.patch.object(FF, "_inflight_acquire", slow):
            asyncio.run(go())
        self.assertEqual(self.rows(), 0)

    def test_deployment_id_of_a_local_lane_is_capped(self):
        # litellm routes a deployment id (local-orch-mlx) straight to the local
        # server, so it must count against the peer cap like the lane name.
        self.policy(peer_local_inflight=1)
        a = self.mint("a")
        b = self.mint("b")
        one, two = self.concurrent(self.req(a, "local-orch-mlx"),
                                   self.req(b, "local-sub-mlx", PEER2))
        self.assertEqual(reply(one)[0], 200)
        self.assertEqual(reply(two)[0], 429)

    def test_a_failed_release_is_retried(self):
        self.policy(peer_local_inflight=1)
        self.app = Upstream()
        a = self.mint("a")
        real = FF.ferry_keys_usage.Usage.release if hasattr(FF, "ferry_keys_usage") else None
        calls = []
        usage_cls = type(FF._usage())
        orig = usage_cls.release

        def flaky(self_, row_id):
            calls.append(row_id)
            if len(calls) == 1:
                raise RuntimeError("database is locked")
            return orig(self_, row_id)

        with mock.patch.object(usage_cls, "release", flaky), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(reply(drive(self.mw(), "/v1/chat/completions", bearer(a),
                                         chat("local-orch"))[1])[0], 200)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.rows(), 0)

    def test_a_second_cancel_cannot_orphan_the_row(self):
        self.policy(peer_local_inflight=1)
        a = self.mint("a")
        mw = self.mw()
        real = FF._inflight_acquire
        import threading
        started = threading.Event()

        def slow(*args, **kwargs):
            started.set()
            time.sleep(0.4)
            return real(*args, **kwargs)

        async def go():
            scope, body = self.req(a)
            task = asyncio.ensure_future(run(mw, scope, body))
            while not started.is_set():
                await asyncio.sleep(0.01)
            task.cancel()
            await asyncio.sleep(0.1)
            task.cancel()          # lands while the release waits on the insert
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.8)

        with mock.patch.object(FF, "_inflight_acquire", slow):
            asyncio.run(go())
        self.assertEqual(self.rows(), 0)

    def test_the_release_probe_can_fail(self):
        # Control for the two release tests: with release disabled the slot
        # stays taken, so the follow-up request IS refused.
        self.policy(peer_local_inflight=1)
        self.app = Upstream()
        a = self.mint("a")
        with mock.patch.object(FF, "_inflight_release", lambda row_id: None, create=True):
            self.assertEqual(reply(drive(self.mw(), "/v1/chat/completions", bearer(a),
                                         chat("local-orch"))[1])[0], 200)
        self.assertEqual(self.rows(), 1)
        self.assertEqual(reply(drive(self.mw(), "/v1/chat/completions", bearer(a),
                                     chat("local-orch"))[1])[0], 429)

    def test_a_non_string_model_is_not_a_500(self):
        self.policy(peer_local_inflight=1)
        self.app = Upstream()
        a = self.mint("a")
        body = json.dumps({"model": ["local-orch"], "messages": []}).encode()
        _, sent = drive(self.mw(), "/v1/chat/completions", bearer(a), body)
        self.assertEqual(reply(sent)[0], 200)

    def test_policy_off_never_opens_the_usage_db_for_bare_peers(self):
        self.app = Upstream()
        self.assertEqual(self.status(body=chat("local-orch"))[0], 200)
        self.assertFalse(os.path.exists(self.db))


class TestUsageInflight(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ferry-lanpeers-usage-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.usage = U.Usage(os.path.join(self.dir, "u.sqlite"))

    def test_caps_and_release(self):
        local = ("local-orch", "local-sub")
        ok, first = self.usage.acquire("a", "local-orch", key_cap=None,
                                       local_cap=1, local_lanes=local)
        self.assertTrue(ok.ok)
        no, none = self.usage.acquire("b", "local-sub", key_cap=None,
                                      local_cap=1, local_lanes=local)
        self.assertFalse(no.ok)
        self.assertIsNone(none)
        self.assertGreaterEqual(no.retry_after, 1)
        self.assertTrue(self.usage.acquire("b", "flash", key_cap=None,
                                           local_cap=1, local_lanes=local)[0].ok)
        self.usage.release(first)
        self.assertTrue(self.usage.acquire("b", "local-sub", key_cap=None,
                                           local_cap=1, local_lanes=local)[0].ok)

    def test_dead_pid_rows_are_reaped(self):
        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        local = ("local-orch",)
        ok, _ = self.usage.acquire("a", "local-orch", key_cap=None, local_cap=1,
                                   local_lanes=local, pid=proc.pid)
        self.assertTrue(ok.ok)
        ok, _ = self.usage.acquire("b", "local-orch", key_cap=None, local_cap=1,
                                   local_lanes=local)
        self.assertTrue(ok.ok)
        ok, _ = self.usage.acquire("c", "local-orch", key_cap=None, local_cap=1,
                                   local_lanes=local)
        self.assertFalse(ok.ok)


class TestKeyFields(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ferry-lanpeers-keys-")
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = os.path.join(self.dir, "keys.json")
        self.db = os.path.join(self.dir, "u.sqlite")
        patcher = mock.patch.dict(os.environ, {"FERRY_KEYS_FILE": self.path,
                                               "FERRY_KEYS_DB": self.db})
        patcher.start()
        self.addCleanup(patcher.stop)

    def entry(self, name):
        return K.find(K.load(), name)

    def test_add_and_update_accept_sources_and_concurrency(self):
        K.add("a", sources=["192.0.2.0/24", "198.51.100.4"], concurrency=2)
        self.assertEqual(self.entry("a")["sources"], ["192.0.2.0/24", "198.51.100.4"])
        self.assertEqual(self.entry("a")["concurrency"], 2)
        K.update("a", sources=None, concurrency=None)
        self.assertIsNone(self.entry("a")["sources"])
        self.assertIsNone(self.entry("a")["concurrency"])
        K.update("a", sources=["192.0.2.1/24"])   # host bits allowed (strict=False)
        self.assertEqual(self.entry("a")["sources"], ["192.0.2.1/24"])

    def test_bad_values_are_refused(self):
        for kwargs in ({"sources": []}, {"sources": "192.0.2.1"}, {"sources": ["nope"]},
                       {"sources": [""]}, {"sources": [5]}, {"concurrency": 0},
                       {"concurrency": True}, {"concurrency": "2"}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(K.KeyNameError):
                    K.add("b", **kwargs)
                self.assertFalse(os.path.exists(self.path))

    def test_a_bad_value_in_the_store_fails_closed(self):
        K.add("a")
        with open(self.path) as fh:
            doc = json.load(fh)
        doc["keys"][0]["sources"] = ["nope"]
        with open(self.path, "w") as fh:
            json.dump(doc, fh)
        with self.assertRaises(K.KeyStoreError):
            K.load()

    def cli(self, *argv):
        import ferry_keys_cli as C
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = C.main(list(argv))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_cli_add_set_and_list(self):
        code, out, err = self.cli("add", "a", "--sources", "192.0.2.0/24,198.51.100.4",
                                  "--concurrency", "2")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.entry("a")["sources"], ["192.0.2.0/24", "198.51.100.4"])
        self.assertEqual(self.entry("a")["concurrency"], 2)
        code, out, err = self.cli("list")
        self.assertEqual(code, 0, err)
        header, *rows = out.splitlines()
        self.assertEqual(header.split()[-2:], ["SOURCES", "CONCURRENCY"])
        self.assertEqual(rows[0].split()[-2:], ["192.0.2.0/24,198.51.100.4", "2"])
        code, _, err = self.cli("set", "a", "--sources", "none", "--concurrency", "none")
        self.assertEqual(code, 0, err)
        self.assertIsNone(self.entry("a")["sources"])
        self.assertIsNone(self.entry("a")["concurrency"])
        code, _, err = self.cli("set", "a", "--concurrency", "3")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.entry("a")["concurrency"], 3)

    def test_cli_list_without_the_new_fields_keeps_its_header(self):
        self.cli("add", "a")
        header = self.cli("list")[1].splitlines()[0]
        self.assertNotIn("SOURCES", header)

    def test_cli_rejects_bad_values(self):
        for argv in (("add", "x", "--sources", "nope"), ("add", "x", "--sources", ","),
                     ("add", "x", "--concurrency", "0"), ("set", "x", "--concurrency", "-1"),
                     ("add", "x", "--concurrency", "none")):
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv)[0], 2)
        self.assertFalse(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main()

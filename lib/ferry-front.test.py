#!/usr/bin/env python3
"""Stdlib unittest for the lane-catalogue filter.

Run:  python3 lib/ferry-front.test.py

front/ferry_front.py wraps litellm's proxy app so `/v1/models` advertises only
the lanes, not the fallback deployments a client must never select directly.

Two properties matter more than the filtering itself:

  1. The inference path must not be touched. The middleware sits in front of
     EVERY request, so a wrapper accidentally left around `send` would put
     Python between the client and every streamed token. The tests below assert
     the wrapped app receives the caller's ORIGINAL send callable, by identity.

  2. It must fail open. A visible fallback hop is a wart; a front door that
     refuses to answer is an outage. Every malformed input is asserted to pass
     the upstream body through byte-for-byte.

No litellm import is needed: the filter and the middleware are exercised
directly, so the suite runs offline in milliseconds.
"""
import asyncio
import copy
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import unittest.mock
from unittest import mock  # noqa: E402

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "front"))
# Never the host's real ~/.config/ferry/lan.json: with it present, off-box test peers would be refused.
os.environ["FERRY_LAN_FILE"] = "/nonexistent/ferry-test-lan.json"

from ferry_front import (  # noqa: E402
    LaneCatalogueFilter,
    _public_lane_names,
    filter_catalogue,
)

LANES = frozenset({"orch", "flash"})


def body(*ids):
    return json.dumps({
        "object": "list",
        "data": [{"id": i, "object": "model"} for i in ids],
    }).encode()


def ids(payload):
    return [item["id"] for item in json.loads(payload)["data"]]


class TestFilterCatalogue(unittest.TestCase):
    def test_drops_everything_not_marked_public(self):
        out = filter_catalogue(body("orch", "orch-deepseek", "flash", "flash-gem"), LANES)
        self.assertEqual(ids(out), ["orch", "flash"])

    def test_preserves_the_envelope(self):
        out = filter_catalogue(body("orch", "orch-deepseek"), LANES)
        self.assertEqual(json.loads(out)["object"], "list")

    def test_no_change_returns_none(self):
        # Signals "send the upstream bytes", so an untouched body is never
        # re-serialized under us.
        self.assertIsNone(filter_catalogue(body("orch", "flash"), LANES))

    def test_empty_public_set_returns_none(self):
        self.assertIsNone(filter_catalogue(body("orch", "orch-deepseek"), frozenset()))

    def test_would_empty_a_populated_catalogue_returns_none(self):
        # A config predating the marker would otherwise leave every client
        # staring at an empty model list — worse than the leak being fixed.
        self.assertIsNone(filter_catalogue(body("a", "b"), LANES))

    def test_non_json_returns_none(self):
        self.assertIsNone(filter_catalogue(b"<html>gateway timeout</html>", LANES))

    def test_unexpected_shape_returns_none(self):
        self.assertIsNone(filter_catalogue(json.dumps({"error": "nope"}).encode(), LANES))
        self.assertIsNone(filter_catalogue(json.dumps([1, 2]).encode(), LANES))

    def test_non_dict_entries_are_dropped_not_fatal(self):
        payload = json.dumps({"data": ["junk", {"id": "orch"}]}).encode()
        self.assertEqual(ids(filter_catalogue(payload, LANES)), ["orch"])


class TestPublicLaneNames(unittest.TestCase):
    def _write(self, text):
        fd, path = tempfile.mkstemp(suffix=".yaml")
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        self.addCleanup(os.unlink, path)
        return path

    def test_reads_the_public_marker(self):
        path = self._write("""
model_list:
  - model_name: orch
    model_info: {id: a, public: true}
  - model_name: orch-deepseek
    model_info: {id: b}
  - model_name: flash
    model_info: {public: true}
""")
        self.assertEqual(_public_lane_names(path), frozenset({"orch", "flash"}))

    def test_a_truthy_string_is_not_public(self):
        # `public: "yes"` is a typo, not an opt-in. Only the boolean counts, so
        # a stray value cannot quietly widen what is advertised.
        path = self._write("model_list:\n  - {model_name: orch, model_info: {public: 'yes'}}\n")
        self.assertEqual(_public_lane_names(path), frozenset())

    def test_missing_file_is_empty_not_an_error(self):
        self.assertEqual(_public_lane_names("/nonexistent/ferry.yaml"), frozenset())
        self.assertEqual(_public_lane_names(""), frozenset())

    def test_unparseable_yaml_is_empty_not_an_error(self):
        path = self._write("model_list: [oops\n  broken: :\n")
        self.assertEqual(_public_lane_names(path), frozenset())

    def test_a_config_with_no_markers_is_empty(self):
        path = self._write("model_list:\n  - {model_name: orch, model_info: {id: a}}\n")
        self.assertEqual(_public_lane_names(path), frozenset())


class RecordingApp:
    """A minimal ASGI app that records exactly what it was handed."""

    def __init__(self, payload=b"", status=200, headers=None, chunks=None):
        self.payload = payload
        self.status = status
        self.headers = headers or [(b"content-type", b"application/json")]
        self.chunks = chunks
        self.seen_send = None
        self.seen_receive = None
        self.calls = 0

    async def __call__(self, scope, receive, send):
        self.calls += 1
        self.seen_send = send
        self.seen_receive = receive
        await send({
            "type": "http.response.start",
            "status": self.status,
            "headers": list(self.headers),
        })
        if self.chunks is None:
            await send({"type": "http.response.body", "body": self.payload})
            return
        for index, chunk in enumerate(self.chunks):
            await send({
                "type": "http.response.body",
                "body": chunk,
                "more_body": index < len(self.chunks) - 1,
            })


async def drive(middleware, path, scope_type="http"):
    sent = []

    async def send(message):
        sent.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    await middleware({"type": scope_type, "path": path}, receive, send)
    return sent, send


def collect(sent):
    start = next(m for m in sent if m["type"] == "http.response.start")
    payload = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start, payload


class TestMiddleware(unittest.TestCase):
    def test_the_inference_path_is_handed_the_original_send(self):
        # THE test. If this ever fails, every streamed token is being funnelled
        # through this module's Python instead of going straight out. The header
        # stripper wraps `send` by default, so this identity holds only with the
        # strip off — which is what proves the strip is the ONLY new wrapper.
        app = RecordingApp(b"whatever")
        mw = LaneCatalogueFilter(app, LANES)
        os.environ["FERRY_STRIP_HEADERS"] = "0"
        try:
            _, send = asyncio.run(drive(mw, "/v1/chat/completions"))
        finally:
            os.environ.pop("FERRY_STRIP_HEADERS", None)
        self.assertIs(app.seen_send, send)

    def test_the_inference_path_strips_identity_headers_by_default(self):
        # The strip wraps `send` and drops the identity headers — the lane
        # abstraction extends to the header surface. Bodies stay untouched.
        app = RecordingApp(b"whatever", headers=[
            (b"content-type", b"text/event-stream"),
            (b"x-litellm-model-name", b"anthropic/k3"),
            (b"x-litellm-model-id", b"kimi-k3-heavy"),
            (b"x-litellm-model-api-base", b"https://api.kimi.com/coding"),
            (b"x-litellm-model-group", b"heavy"),
            (b"x-litellm-response-cost", b"0.0"),
        ])
        mw = LaneCatalogueFilter(app, LANES)
        sent, _ = asyncio.run(drive(mw, "/v1/chat/completions"))
        start = next(m for m in sent if m["type"] == "http.response.start")
        keys = [k for k, _ in start["headers"]]
        for gone in (b"x-litellm-model-name", b"x-litellm-model-id",
                     b"x-litellm-model-api-base", b"x-litellm-model-group"):
            self.assertNotIn(gone, keys)
        # cost/timing and content-type survive — they leak nothing.
        self.assertIn(b"x-litellm-response-cost", keys)
        self.assertIn(b"content-type", keys)

    def test_the_inference_path_strips_provider_headers_but_keeps_backoff_hints(self):
        # The llm_provider-* family forwards the upstream's own headers — its
        # set-cookie Domain names the vendor, the cf-ray names the PoP. Strip it
        # all EXCEPT the rate-limit / retry hints a client uses to back off.
        app = RecordingApp(b"whatever", headers=[
            (b"llm_provider-server", b"cloudflare"),
            (b"llm_provider-set-cookie", b"__cf_bm=x; Domain=kimi.com"),
            (b"llm_provider-cf-ray", b"a35a-LAX"),
            (b"llm_provider-x-trace-id", b"4768a4"),
            (b"llm_provider-x-ratelimit-remaining", b"59"),
            (b"llm_provider-retry-after", b"2"),
            (b"retry-after", b"3"),
            (b"content-type", b"application/json"),
        ])
        mw = LaneCatalogueFilter(app, LANES)
        sent, _ = asyncio.run(drive(mw, "/v1/chat/completions"))
        start = next(m for m in sent if m["type"] == "http.response.start")
        keys = [k for k, _ in start["headers"]]
        for gone in (b"llm_provider-server", b"llm_provider-set-cookie",
                     b"llm_provider-cf-ray", b"llm_provider-x-trace-id"):
            self.assertNotIn(gone, keys)
        # backoff/rate-limit hints survive.
        self.assertIn(b"llm_provider-x-ratelimit-remaining", keys)
        self.assertIn(b"llm_provider-retry-after", keys)
        self.assertIn(b"retry-after", keys)
        self.assertIn(b"content-type", keys)

    def test_strip_header_predicate(self):
        sh = FF._strip_header
        # identity + provider-identity stripped
        for n in (b"x-litellm-model-name", b"llm_provider-set-cookie",
                  b"llm_provider-cf-ray", b"llm-provider-server"):
            self.assertTrue(sh(n), n)
        # optimization/backoff + cost kept
        for n in (b"llm_provider-x-ratelimit-limit", b"llm_provider-retry-after",
                  b"retry-after", b"x-litellm-response-cost",
                  b"content-type", b"x-litellm-attempted-fallbacks"):
            self.assertFalse(sh(n), n)

    def test_the_strip_keeps_headers_for_a_loopback_client(self):
        # ferry-dash's probe reads x-litellm-model-name over 127.0.0.1 — the
        # control plane keeps full headers.
        app = RecordingApp(b"whatever", headers=[
            (b"x-litellm-model-name", b"anthropic/k3"),
        ])
        mw = LaneCatalogueFilter(app, LANES)
        sent = []

        async def send(m):
            sent.append(m)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {"type": "http", "path": "/v1/chat/completions",
                 "client": ("127.0.0.1", 5000)}
        asyncio.run(mw(scope, receive, send))
        start = next(m for m in sent if m["type"] == "http.response.start")
        self.assertIn((b"x-litellm-model-name", b"anthropic/k3"),
                      start["headers"])

    def test_the_strip_can_be_disabled(self):
        app = RecordingApp(b"whatever", headers=[
            (b"x-litellm-model-name", b"anthropic/k3"),
        ])
        mw = LaneCatalogueFilter(app, LANES)
        os.environ["FERRY_STRIP_HEADERS"] = "0"
        try:
            sent, _ = asyncio.run(drive(mw, "/v1/chat/completions"))
        finally:
            os.environ.pop("FERRY_STRIP_HEADERS", None)
        start = next(m for m in sent if m["type"] == "http.response.start")
        self.assertIn((b"x-litellm-model-name", b"anthropic/k3"),
                      start["headers"])

    def test_the_model_listing_is_not_handed_the_original_send(self):
        # The converse, so the test above cannot pass by the middleware being
        # inert everywhere.
        app = RecordingApp(body("orch", "orch-deepseek"))
        mw = LaneCatalogueFilter(app, LANES)
        _, send = asyncio.run(drive(mw, "/v1/models"))
        self.assertIsNot(app.seen_send, send)

    def test_a_non_http_scope_passes_straight_through(self):
        app = RecordingApp(b"")
        mw = LaneCatalogueFilter(app, LANES)
        _, send = asyncio.run(drive(mw, "/v1/models", scope_type="websocket"))
        self.assertIs(app.seen_send, send)

    def test_an_empty_public_set_disables_the_wrapper_entirely(self):
        app = RecordingApp(body("orch", "orch-deepseek"))
        mw = LaneCatalogueFilter(app, frozenset())
        _, send = asyncio.run(drive(mw, "/v1/models"))
        self.assertIs(app.seen_send, send)

    def test_filters_the_listing(self):
        app = RecordingApp(body("orch", "orch-deepseek", "flash", "flash-gem"))
        sent, _ = asyncio.run(drive(LaneCatalogueFilter(app, LANES), "/v1/models"))
        _, payload = collect(sent)
        self.assertEqual(ids(payload), ["orch", "flash"])

    def test_bare_models_path_is_filtered_too(self):
        # openai-compatible clients hit both spellings.
        app = RecordingApp(body("orch", "orch-deepseek"))
        sent, _ = asyncio.run(drive(LaneCatalogueFilter(app, LANES), "/models"))
        _, payload = collect(sent)
        self.assertEqual(ids(payload), ["orch"])

    def test_content_length_matches_the_rewritten_body(self):
        # A stale content-length is how a client hangs waiting for bytes that
        # are never coming.
        original = body("orch", "orch-deepseek", "flash-gem")
        app = RecordingApp(
            original,
            headers=[(b"content-type", b"application/json"),
                     (b"content-length", str(len(original)).encode())],
        )
        sent, _ = asyncio.run(drive(LaneCatalogueFilter(app, LANES), "/v1/models"))
        start, payload = collect(sent)
        lengths = [v for k, v in start["headers"] if k.lower() == b"content-length"]
        self.assertEqual(lengths, [str(len(payload)).encode()])
        self.assertLess(len(payload), len(original))

    def test_other_headers_and_status_survive(self):
        app = RecordingApp(
            body("orch", "orch-deepseek"),
            status=200,
            headers=[(b"content-type", b"application/json"), (b"x-request-id", b"abc")],
        )
        sent, _ = asyncio.run(drive(LaneCatalogueFilter(app, LANES), "/v1/models"))
        start, _ = collect(sent)
        self.assertEqual(start["status"], 200)
        self.assertIn((b"x-request-id", b"abc"), start["headers"])

    def test_a_chunked_listing_is_reassembled_before_filtering(self):
        raw = body("orch", "orch-deepseek", "flash")
        half = len(raw) // 2
        app = RecordingApp(chunks=[raw[:half], raw[half:]])
        sent, _ = asyncio.run(drive(LaneCatalogueFilter(app, LANES), "/v1/models"))
        _, payload = collect(sent)
        self.assertEqual(ids(payload), ["orch", "flash"])

    def test_an_error_body_on_the_listing_path_is_passed_through(self):
        app = RecordingApp(b"upstream exploded", status=500,
                           headers=[(b"content-type", b"text/plain")])
        sent, _ = asyncio.run(drive(LaneCatalogueFilter(app, LANES), "/v1/models"))
        start, payload = collect(sent)
        self.assertEqual(start["status"], 500)
        self.assertEqual(payload, b"upstream exploded")


class TestShippedConfigTemplate(unittest.TestCase):
    """The template must mark its lanes, or the filter is inert where it ships."""

    def test_the_route_template_marks_exactly_its_lanes(self):
        import yaml

        path = os.path.join(REPO, "litellm-route-example.yaml")
        with open(path) as handle:
            cfg = yaml.safe_load(handle)
        names = {m["model_name"] for m in cfg["model_list"]}
        public = _public_lane_names(path)

        self.assertTrue(public, "no lane in the shipped template marks public: true")
        self.assertTrue(public <= names)

        # The property that matters is narrower than "is a fallback target".
        # A lane may legitimately be one — the template spills `flash` onto
        # `orch` — and `orch` still has a chain of its own, so a client that
        # picks it is not stranded. What must never be advertised is a
        # deployment reachable ONLY as a hop: a fallback target that is not
        # itself a key in `fallbacks`, and therefore has no failover behind it.
        keys = {g for entry in cfg["router_settings"]["fallbacks"] for g in entry}
        targets = {
            t for entry in cfg["router_settings"]["fallbacks"]
            for ts in entry.values() for t in ts
        }
        hop_only = {t for t in targets if t in names and t not in keys}
        self.assertTrue(hop_only, "template has no hop-only deployment to check")
        for hop in sorted(hop_only):
            self.assertNotIn(
                hop, public,
                f"{hop!r} is reachable only as a fallback hop but is marked "
                "public; a client selecting it gets no failover at all",
            )

    def test_every_openrouter_deployment_sorts_providers_by_throughput(self):
        """OpenRouter's default is price-weighted; the template asks for speed.

        The knob is `extra_body.provider.sort: throughput` on the deployment,
        forwarded verbatim by litellm's openrouter transform. It has to be on
        EVERY openrouter/ deployment: a hop that lacks it silently lands on the
        cheapest provider (Z.AI at 22 tok/s for GLM 5.3 Flash on 2026-09-02,
        against 86-111 at the top), and nothing downstream can tell.
        """
        import yaml

        path = os.path.join(REPO, "litellm-route-example.yaml")
        with open(path) as handle:
            cfg = yaml.safe_load(handle)
        openrouter = [
            m for m in cfg["model_list"]
            if str(m.get("litellm_params", {}).get("model", "")).startswith("openrouter/")
        ]
        self.assertTrue(openrouter, "template has no openrouter/ deployment to check")
        for m in openrouter:
            provider = (m["litellm_params"].get("extra_body") or {}).get("provider") or {}
            self.assertEqual(
                provider.get("sort"), "throughput",
                f"{m['model_name']!r} rides OpenRouter without "
                "extra_body.provider.sort: throughput — it will be served by "
                "the cheapest provider, not the fastest",
            )


class TestReorderHotSwap(unittest.TestCase):
    """POST /v1/ferry/reorder swaps router.fallbacks with no restart.

    The rollout gate next to the byte-equivalence gate: a reorder must be
    atomic (all lanes validated before any assignment), must refuse unknown
    hops (litellm would silently skip them at 2am), and must never reach the
    LAN (loopback-only). The middleware is driven with a fake router so the
    suite stays offline; the live test below proves the real Router obeys.
    """

    NAMES = {"heavy", "orch-muse-spark", "orch-zai-glm53"}

    class FakeRouter:
        def __init__(self):
            self.fallbacks = [{"heavy": ["orch-muse-spark"]}]

        def get_model_groups(self):
            return list(TestReorderHotSwap.NAMES)

    def _mw(self, router):
        mw = LaneCatalogueFilter(RecordingApp(b""), LANES)
        prev = FF._live_router
        FF._live_router = lambda: router
        self.addCleanup(setattr, FF, "_live_router", prev)
        return mw

    def _scope(self, path, method="POST"):
        return {"type": "http", "path": path, "method": method,
                "client": ("127.0.0.1", 5000)}

    async def _post(self, mw, doc, path="/v1/ferry/reorder"):
        body = json.dumps(doc).encode()
        msgs = [{"type": "http.request", "body": body, "more_body": False}]
        sent = []

        async def receive():
            return msgs.pop(0) if msgs else {
                "type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)
        await mw(self._scope(path), receive, send)
        start, payload = collect(sent)
        return start["status"], json.loads(payload)

    def test_parse_accepts_the_unified_order_shape(self):
        chains, err = FF.parse_reorder_body(json.dumps(
            {"order": {"heavy": ["heavy", "orch-zai-glm53"]}}).encode())
        self.assertIsNone(err)
        self.assertEqual(chains, {"heavy": ["orch-zai-glm53"]})

    def test_parse_accepts_the_bare_chains_shape(self):
        chains, err = FF.parse_reorder_body(json.dumps(
            {"chains": {"heavy": ["orch-zai-glm53"]}}).encode())
        self.assertIsNone(err)
        self.assertEqual(chains, {"heavy": ["orch-zai-glm53"]})

    def test_parse_rejects_a_non_json_body(self):
        _, err = FF.parse_reorder_body(b"not json{")
        self.assertTrue(err)

    def test_parse_rejects_a_body_with_neither_shape(self):
        _, err = FF.parse_reorder_body(json.dumps({"nope": {}}).encode())
        self.assertIn("order", err)

    def test_parse_rejects_promoting_a_fallback_to_primary(self):
        _, err = FF.parse_reorder_body(json.dumps(
            {"order": {"heavy": ["orch-zai-glm53"]}}).encode())
        self.assertIn("primary changes not yet supported", err)

    def test_validate_refuses_an_unknown_hop(self):
        errs = FF.validate_reorder({"heavy": ["ghost"]}, self.NAMES)
        self.assertTrue(any("ghost" in e for e in errs))

    def test_validate_refuses_an_unknown_lane(self):
        errs = FF.validate_reorder({"ghost": ["heavy"]}, self.NAMES)
        self.assertTrue(any("ghost" in e for e in errs))

    def test_validate_refuses_a_self_fallback(self):
        self.assertTrue(FF.validate_reorder({"heavy": ["heavy"]}, self.NAMES))

    def test_validate_refuses_a_duplicated_hop(self):
        errs = FF.validate_reorder(
            {"heavy": ["orch-muse-spark", "orch-muse-spark"]}, self.NAMES)
        self.assertTrue(any("twice" in e for e in errs))

    def test_validate_accepts_a_sane_chain(self):
        self.assertEqual(FF.validate_reorder(
            {"heavy": ["orch-muse-spark", "orch-zai-glm53"]}, self.NAMES), [])

    def test_a_good_reorder_swaps_the_live_chain(self):
        router = self.FakeRouter()
        status, doc = asyncio.run(self._post(
            self._mw(router), {"chains": {"heavy": ["orch-zai-glm53"]}}))
        self.assertEqual(status, 200)
        self.assertTrue(doc["ok"])
        merged = {}
        for e in router.fallbacks:
            merged.update(e)
        self.assertEqual(merged["heavy"], ["orch-zai-glm53"])

    def test_a_bad_reorder_changes_nothing(self):
        router = self.FakeRouter()
        before = list(router.fallbacks)
        status, doc = asyncio.run(self._post(
            self._mw(router), {"chains": {"heavy": ["ghost"]}}))
        self.assertEqual(status, 409)
        self.assertTrue(doc["errors"])
        self.assertEqual(router.fallbacks, before)

    def test_a_failed_lane_leaves_the_good_lane_untouched(self):
        router = self.FakeRouter()
        before = list(router.fallbacks)
        status, _ = asyncio.run(self._post(self._mw(router), {"chains": {
            "heavy": ["orch-zai-glm53"], "ghost": ["heavy"]}}))
        self.assertEqual(status, 409)
        self.assertEqual(router.fallbacks, before)

    def test_off_host_reorder_is_forbidden(self):
        router = self.FakeRouter()
        mw = self._mw(router)
        scope = {"type": "http", "path": "/v1/ferry/reorder",
                 "method": "POST", "client": ("192.168.1.50", 5000)}

        async def receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}
        sent = []

        async def send(m):
            sent.append(m)
        asyncio.run(mw(scope, receive, send))
        start, _ = collect(sent)
        self.assertEqual(start["status"], 403)
        self.assertEqual(router.fallbacks, [{"heavy": ["orch-muse-spark"]}])

    def test_chains_reads_back_the_live_state(self):
        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = []

        async def send(m):
            sent.append(m)
        asyncio.run(self._mw(self.FakeRouter())(
            self._scope("/v1/ferry/chains", "GET"), receive, send))
        start, payload = collect(sent)
        self.assertEqual(start["status"], 200)
        self.assertEqual(dict(json.loads(payload)["chains"]),
                         {"heavy": ["orch-muse-spark"]})

    def test_reorder_paths_are_never_tapped_as_inference(self):
        for path in ("/v1/ferry/chains", "/v1/ferry/reorder",
                     "/v1/ferry/promote", "/v1/ferry/promote/preview"):
            self.assertFalse(FF.is_inference_path(path), path)


class FakeLiveRouter:
    """A litellm Router stand-in with real upsert/delete/index semantics.

    Dict-backed model_list plus the two index maps litellm maintains, so the
    promote tests exercise the same contract service_promote relies on: evict
    by id, upsert under the lane name, resolve-by-group returns the first
    member. If litellm ever changes that contract, the LIVE test (below) is
    the one that catches it — this fake only guards our own logic."""

    def __init__(self):
        self.model_list = [
            {"model_name": "heavy",
             "litellm_params": {"model": "anthropic/k3"},
             "model_info": {"id": "kimi-k3-heavy", "public": True}},
            {"model_name": "orch-muse-spark",
             "litellm_params": {"model": "openrouter/meta/muse-spark-1.3"},
             "model_info": {"id": "or-muse-spark-1"}},
        ]
        self.fallbacks = [{"heavy": ["orch-muse-spark"]}]
        self._reindex()

    def _reindex(self):
        self.model_id_to_deployment_index_map = {
            d["model_info"]["id"]: i for i, d in enumerate(self.model_list)}
        idx = {}
        for i, d in enumerate(self.model_list):
            idx.setdefault(d["model_name"], []).append(i)
        self.model_name_to_deployment_indices = idx

    def get_model_groups(self):
        return [{"model_name": n} for n in self.model_name_to_deployment_indices]

    def get_deployment_by_model_group_name(self, name):
        ids = self.model_name_to_deployment_indices.get(name, [])
        if not ids:
            return None
        d = self.model_list[ids[0]]
        return type("Dep", (), {"to_json": lambda self, **k: dict(d)})()

    def delete_deployment(self, id):
        i = self.model_id_to_deployment_index_map.get(id)
        if i is None:
            return None
        item = self.model_list.pop(i)
        self._reindex()
        return item

    def upsert_deployment(self, deployment):
        new = {"model_name": deployment.model_name,
               "litellm_params": dict(deployment.litellm_params
                                      if isinstance(deployment.litellm_params, dict)
                                      else deployment.litellm_params),
               "model_info": dict(deployment.model_info
                                  if isinstance(deployment.model_info, dict)
                                  else deployment.model_info)}
        old = self.model_id_to_deployment_index_map.get(new["model_info"]["id"])
        if old is not None:
            self.model_list.pop(old)
        self.model_list.append(new)
        self._reindex()
        return deployment


class TestPromoteHotSwap(unittest.TestCase):
    """POST /v1/ferry/promote swaps two backends with no restart.

    The operation is a BACKEND SWAP, not a reseat: lane and hop trade
    litellm_params under fresh ids, names and chains untouched. The guards
    that matter: the hop must already be in the lane's chain (no inventing
    backends), ids are minted server-side or freshness-checked (a reused id
    inherits the old backend's cooldowns, usage, and provider client), and a
    failed swap changes nothing."""

    def _mw(self, router):
        mw = LaneCatalogueFilter(RecordingApp(b""), LANES)
        prev = FF._live_router
        FF._live_router = lambda: router
        self.addCleanup(setattr, FF, "_live_router", prev)
        return mw

    def _scope(self, path):
        return {"type": "http", "path": path, "method": "POST",
                "client": ("127.0.0.1", 5000)}

    async def _post(self, mw, path, doc):
        body = json.dumps(doc).encode()
        msgs = [{"type": "http.request", "body": body, "more_body": False}]
        sent = []

        async def receive():
            return msgs.pop(0) if msgs else {
                "type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)
        await mw(self._scope(path), receive, send)
        start, payload = collect(sent)
        return start["status"], json.loads(payload)

    def test_parse_needs_lane_and_hop(self):
        for doc, frag in (({"lane": "heavy"}, "hop"),
                          ({"hop": "x"}, "lane"),
                          ({"lane": "heavy", "hop": "heavy"}, "already its own")):
            _, _, _, err = FF.parse_promote_body(json.dumps(doc).encode())
            self.assertIn(frag, err)

    def test_validate_refuses_a_hop_outside_the_chain(self):
        router = FakeLiveRouter()
        router.fallbacks = [{"heavy": []}]
        errs = FF.validate_promote(router, "heavy", "orch-muse-spark")
        self.assertTrue(any("not in" in e for e in errs), errs)

    def test_validate_refuses_an_unknown_hop(self):
        errs = FF.validate_promote(FakeLiveRouter(), "heavy", "ghost")
        self.assertTrue(any("ghost" in e for e in errs))

    def test_validate_refuses_an_unknown_lane(self):
        errs = FF.validate_promote(FakeLiveRouter(), "ghost", "heavy")
        self.assertTrue(any("ghost" in e for e in errs))

    def test_validate_refuses_a_reused_id(self):
        errs = FF.validate_promote(FakeLiveRouter(), "heavy", "orch-muse-spark",
                                   {"lane_id": "kimi-k3-heavy"})
        self.assertTrue(any("already served" in e for e in errs), errs)

    def test_a_good_swap_trades_backends_under_fresh_ids(self):
        router = FakeLiveRouter()
        ok, errs, ids = FF.service_promote(router, "heavy", "orch-muse-spark")
        self.assertTrue(ok, errs)
        lane = router.get_deployment_by_model_group_name("heavy").to_json()
        hop = router.get_deployment_by_model_group_name(
            "orch-muse-spark").to_json()
        self.assertEqual(lane["litellm_params"]["model"],
                         "openrouter/meta/muse-spark-1.3")
        self.assertEqual(hop["litellm_params"]["model"], "anthropic/k3")
        # Fresh ids, minted server-side — neither old id survives.
        self.assertNotIn(ids["lane"], ("kimi-k3-heavy", "or-muse-spark-1"))
        self.assertNotIn(ids["hop"], ("kimi-k3-heavy", "or-muse-spark-1"))
        self.assertNotEqual(ids["lane"], ids["hop"])
        self.assertEqual(lane["model_info"]["id"], ids["lane"])
        self.assertEqual(hop["model_info"]["id"], ids["hop"])
        self.assertNotIn("kimi-k3-heavy",
                         router.model_id_to_deployment_index_map)
        self.assertNotIn("or-muse-spark-1",
                         router.model_id_to_deployment_index_map)
        # Chains untouched — the demoted backend still serves under the hop.
        merged = {}
        for e in router.fallbacks:
            merged.update(e)
        self.assertEqual(merged["heavy"], ["orch-muse-spark"])

    def test_a_supplied_id_pair_is_honoured_for_file_echo(self):
        # The dash echoes the LIVE ids into the file so the two agree; the
        # pair still originates server-side (minted before the file write),
        # never from the user's keyboard.
        router = FakeLiveRouter()
        ok, errs, ids = FF.service_promote(
            router, "heavy", "orch-muse-spark",
            {"lane_id": "heavy-promoted-X", "hop_id": "muse-promoted-X"})
        self.assertTrue(ok, errs)
        self.assertEqual(ids, {"lane": "heavy-promoted-X",
                               "hop": "muse-promoted-X"})

    def test_a_failed_swap_changes_nothing(self):
        router = FakeLiveRouter()
        before_list = [dict(d) for d in router.model_list]
        before_fb = [dict(e) for e in router.fallbacks]
        ok, errs, ids = FF.service_promote(router, "heavy", "ghost")
        self.assertFalse(ok)
        self.assertIsNone(ids)
        self.assertEqual(router.model_list, before_list)
        self.assertEqual(router.fallbacks, before_fb)

    def test_promote_endpoint_swaps_live(self):
        router = FakeLiveRouter()
        status, doc = asyncio.run(self._post(
            self._mw(router), "/v1/ferry/promote",
            {"lane": "heavy", "hop": "orch-muse-spark"}))
        self.assertEqual(status, 200)
        self.assertTrue(doc["ok"])
        self.assertIn("ids", doc)

    def test_promote_preview_touches_nothing(self):
        router = FakeLiveRouter()
        before = [dict(d) for d in router.model_list]
        status, doc = asyncio.run(self._post(
            self._mw(router), "/v1/ferry/promote/preview",
            {"lane": "heavy", "hop": "orch-muse-spark"}))
        self.assertEqual(status, 200)
        self.assertEqual(doc["old_lane_model"], "anthropic/k3")
        self.assertEqual(doc["old_hop_model"],
                         "openrouter/meta/muse-spark-1.3")
        self.assertEqual(router.model_list, before)

    def test_promote_is_loopback_only(self):
        router = FakeLiveRouter()
        mw = self._mw(router)
        scope = {"type": "http", "path": "/v1/ferry/promote",
                 "method": "POST", "client": ("192.168.1.50", 5000)}

        async def receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}
        sent = []

        async def send(m):
            sent.append(m)
        asyncio.run(mw(scope, receive, send))
        start, _ = collect(sent)
        self.assertEqual(start["status"], 403)


import ferry_front as FF  # noqa: E402


class TestEventTap(unittest.TestCase):
    """The tap reads attribution headers off the response.

    `test_the_inference_path_is_handed_the_original_send` above stays true and
    unmodified: with the tap OFF — the default — the wrapped app still gets the
    caller's own send by identity. When the tap is ON the wrapper does exist,
    and the property that has to survive is no longer "no wrapper" but "the
    bytes are identical". The equivalence test below is what proves that, and it
    is the rollout gate: if it fails, the tap does not ship enabled.
    """

    ATTRIB = [
        (b"content-type", b"text/event-stream"),
        (b"x-litellm-model-group", b"flash"),
        (b"x-litellm-model-id", b"flash-alt-1"),
        (b"x-litellm-model-name", b"someprovider/some-model"),
        (b"x-litellm-attempted-fallbacks", b"1"),
        (b"x-litellm-fallback-errors",
         b'[{"message":"m","type":"RateLimitError","param":null,"code":"429"}]'),
    ]

    def setUp(self):
        self._prev = os.environ.get("FERRY_EVENTS")
        self._prev_strip = os.environ.get("FERRY_STRIP_HEADERS")
        self._dir = tempfile.mkdtemp()
        self.path = os.path.join(self._dir, "ferry-events.ndjson")

    def tearDown(self):
        FF.reset_tap(None)
        if self._prev is None:
            os.environ.pop("FERRY_EVENTS", None)
        else:
            os.environ["FERRY_EVENTS"] = self._prev
        if self._prev_strip is None:
            os.environ.pop("FERRY_STRIP_HEADERS", None)
        else:
            os.environ["FERRY_STRIP_HEADERS"] = self._prev_strip

    def _app(self):
        return RecordingApp(headers=list(self.ATTRIB),
                            chunks=[b"a", b"bb", b"ccc"])

    def _drive(self, enabled, path="/v1/chat/completions"):
        os.environ["FERRY_EVENTS"] = "on" if enabled else "off"
        FF.reset_tap(self.path if enabled else None)
        app = self._app()
        sent, send = asyncio.run(drive(LaneCatalogueFilter(app, LANES), path))
        return app, sent, send

    # ── the gate ───────────────────────────────────────────────────────────
    def test_the_byte_stream_is_identical_with_and_without_the_tap(self):
        # Byte identity is the tap's invariant, so the strip (a separate,
        # header-only concern) is held off here to isolate it.
        os.environ["FERRY_STRIP_HEADERS"] = "0"
        _, with_tap, _ = self._drive(True)
        _, without, _ = self._drive(False)
        self.assertEqual(with_tap, without)

    def test_chunk_boundaries_and_more_body_survive(self):
        _, sent, _ = self._drive(True)
        bodies = [(m.get("body"), m.get("more_body")) for m in sent
                  if m["type"] == "http.response.body"]
        self.assertEqual(bodies, [(b"a", True), (b"bb", True), (b"ccc", False)])

    def test_headers_are_not_rewritten_on_the_hot_path(self):
        os.environ["FERRY_STRIP_HEADERS"] = "0"
        _, sent, _ = self._drive(True)
        start = next(m for m in sent if m["type"] == "http.response.start")
        self.assertEqual(start["headers"], list(self.ATTRIB))
        self.assertNotIn(b"content-length", dict(start["headers"]))

    def test_the_tap_still_records_full_attribution_when_headers_are_stripped(self):
        # The strip runs AFTER the tap reads the headers, so the event keeps the
        # real lane/deployment even though the client never sees them.
        os.environ["FERRY_STRIP_HEADERS"] = "1"
        _, sent, _ = self._drive(True)
        FF.tap_flush()
        rec = json.loads(open(self.path).readline())
        self.assertEqual(rec["lane"], "flash")
        self.assertEqual(rec["deployment"], "flash-alt-1")
        self.assertEqual(rec["model"], "someprovider/some-model")
        # ... while the client-facing start line had them stripped.
        start = next(m for m in sent if m["type"] == "http.response.start")
        keys = [k for k, _ in start["headers"]]
        self.assertNotIn(b"x-litellm-model-name", keys)
        self.assertNotIn(b"x-litellm-model-group", keys)

    def test_tap_off_still_hands_over_the_original_send(self):
        os.environ["FERRY_STRIP_HEADERS"] = "0"
        app, _, send = self._drive(False)
        self.assertIs(app.seen_send, send)

    def test_tap_on_wraps_send_and_that_is_the_deliberate_trade(self):
        # The converse of the test above, so neither can pass by the middleware
        # being inert. A wrapper exists when the tap is on; the equivalence test
        # is what makes that acceptable.
        app, _, send = self._drive(True)
        self.assertIsNot(app.seen_send, send)

    # ── what it captures ───────────────────────────────────────────────────
    def test_an_event_carries_the_lane_deployment_and_hop_errors(self):
        self._drive(True)
        FF.tap_flush()
        rec = json.loads(open(self.path).readline())
        self.assertEqual(rec["lane"], "flash")
        self.assertEqual(rec["deployment"], "flash-alt-1")
        self.assertEqual(rec["fallbacks"], 1)
        self.assertEqual(rec["hop_errors"][0]["code"], "429")
        self.assertEqual(rec["status"], 200)

    def test_one_event_per_request_not_one_per_chunk(self):
        self._drive(True)
        FF.tap_flush()
        lines = [l for l in open(self.path) if l.strip()]
        self.assertEqual(len(lines), 1)

    def test_the_event_counts_every_body_byte(self):
        # b"a" + b"bb" + b"ccc" = 6, counted on the way past. The equivalence
        # gate above proves the same bytes still reach the client; this proves
        # the counter read them correctly.
        self._drive(True)
        FF.tap_flush()
        rec = json.loads(open(self.path).readline())
        self.assertEqual(rec["resp_bytes"], 6)

    def test_an_empty_body_counts_zero_bytes(self):
        os.environ["FERRY_EVENTS"] = "on"
        FF.reset_tap(self.path)
        asyncio.run(drive(LaneCatalogueFilter(RecordingApp(
            headers=list(self.ATTRIB), payload=b""), LANES),
            "/v1/chat/completions"))
        FF.tap_flush()
        rec = json.loads(open(self.path).readline())
        self.assertEqual(rec["resp_bytes"], 0)

    def test_a_raising_counter_still_writes_the_record(self):
        # Counting is best-effort; the record is not. A body whose length
        # cannot be read must degrade to 0 counted bytes, never lose the
        # attribution the whole live view runs on.
        os.environ["FERRY_EVENTS"] = "on"
        FF.reset_tap(self.path)

        class WeirdBody:
            def __len__(self):
                raise RuntimeError("no length")

        app = RecordingApp(headers=list(self.ATTRIB),
                           chunks=[WeirdBody(), b"ok"])
        asyncio.run(drive(LaneCatalogueFilter(app, LANES), "/v1/chat/completions"))
        FF.tap_flush()
        rec = json.loads(open(self.path).readline())
        self.assertEqual(rec["resp_bytes"], 2)

    def test_disabled_writes_nothing(self):
        self._drive(False)
        self.assertFalse(os.path.exists(self.path))

    def test_the_model_listing_path_is_not_tapped(self):
        # The catalogue path has its own wrapper and is not a served inference
        # request; an event there would be noise in every per-lane view.
        os.environ["FERRY_EVENTS"] = "on"
        FF.reset_tap(self.path)
        app = RecordingApp(body("orch", "orch-deepseek"))
        asyncio.run(drive(LaneCatalogueFilter(app, LANES), "/v1/models"))
        FF.tap_flush()
        self.assertFalse(os.path.exists(self.path))

    def test_the_listing_is_untapped_even_with_no_public_lanes(self):
        # With an empty public set the catalogue path falls into the SAME branch
        # as inference, so excluding it has to be explicit. Every other test here
        # uses a populated lane set and would miss this.
        os.environ["FERRY_EVENTS"] = "on"
        FF.reset_tap(self.path)
        app = RecordingApp(body("orch"))
        asyncio.run(drive(LaneCatalogueFilter(app, frozenset()), "/v1/models"))
        FF.tap_flush()
        self.assertFalse(os.path.exists(self.path))

    def test_inference_is_still_tapped_with_no_public_lanes(self):
        # The converse, so the exclusion above cannot pass by disabling the tap.
        os.environ["FERRY_EVENTS"] = "on"
        FF.reset_tap(self.path)
        asyncio.run(drive(LaneCatalogueFilter(self._app(), frozenset()),
                          "/v1/chat/completions"))
        FF.tap_flush()
        self.assertTrue(os.path.exists(self.path))

    def test_the_app_is_wrapped_when_the_tap_is_on_but_no_lane_is_public(self):
        # The defect a live run found: build_app returned the RAW litellm app
        # whenever no lane was marked public, so the tap was installed nowhere
        # and captured nothing. Every other test here builds the middleware by
        # hand and therefore cannot see it.
        os.environ["FERRY_EVENTS"] = "on"
        self.assertTrue(FF.should_wrap(frozenset()))

    def test_the_app_is_always_wrapped_for_the_reorder_control_plane(self):
        # The control plane (GET /v1/ferry/chains, POST /v1/ferry/reorder)
        # lives in the middleware, so the app must wrap even with no lanes,
        # no tap, and no strip — otherwise a config needing none of the other
        # three loses its no-restart write path.
        os.environ["FERRY_EVENTS"] = "off"
        os.environ["FERRY_STRIP_HEADERS"] = "0"
        self.assertTrue(FF.should_wrap(frozenset()))

    def test_the_app_is_wrapped_for_stripping_with_no_lanes_and_no_tap(self):
        # Header stripping (on by default) is itself a reason to wrap.
        os.environ["FERRY_EVENTS"] = "off"
        os.environ["FERRY_STRIP_HEADERS"] = "1"
        self.assertTrue(FF.should_wrap(frozenset()))

    def test_the_app_is_wrapped_for_filtering_even_with_the_tap_off(self):
        os.environ["FERRY_EVENTS"] = "off"
        self.assertTrue(FF.should_wrap(frozenset({"flash"})))

    def test_health_and_metrics_paths_are_never_tapped(self):
        # Caught by a live run: /health/liveliness produced a lane:"unknown"
        # event, and both ferry-dash and the exporter poll it every 5s.
        for path in ("/health/liveliness", "/health", "/metrics", "/metrics/",
                     "/v1/models", "/models", "/"):
            self.assertFalse(FF.is_inference_path(path), path)

    def test_every_inference_shape_is_tapped(self):
        for path in ("/v1/chat/completions", "/chat/completions",
                     "/v1/messages", "/v1/responses", "/v1/embeddings",
                     "/v1/chat/completions?stream=true",
                     "/v1beta/models/flash:generateContent",
                     "/v1beta/models/flash:streamGenerateContent"):
            self.assertTrue(FF.is_inference_path(path), path)

    def test_only_gemini_generate_is_tapped_on_v1beta(self):
        for path in ("/v1beta/models/flash:countTokens", "/v1beta/models",
                     "/v1beta/models/flash", "/models/flash:generateContent",
                     "/v1beta/models/a/b:generateContent", "/v1beta/interactions"):
            self.assertFalse(FF.is_inference_path(path), path)

    def test_a_health_request_writes_no_event(self):
        os.environ["FERRY_EVENTS"] = "on"
        FF.reset_tap(self.path)
        asyncio.run(drive(LaneCatalogueFilter(self._app(), LANES),
                          "/health/liveliness"))
        FF.tap_flush()
        self.assertFalse(os.path.exists(self.path))

    # ── fail-open ──────────────────────────────────────────────────────────
    def test_a_raising_tap_does_not_disturb_the_response(self):
        os.environ["FERRY_EVENTS"] = "on"
        FF.reset_tap(self.path)
        app = self._app()
        mw = LaneCatalogueFilter(app, LANES)

        def boom(_rec):
            raise RuntimeError("tap exploded")

        FF._tap().offer = boom
        sent, _ = asyncio.run(drive(mw, "/v1/chat/completions"))
        self.assertEqual([m["type"] for m in sent],
                         ["http.response.start"] + ["http.response.body"] * 3)

    def test_a_non_http_scope_is_never_tapped(self):
        os.environ["FERRY_EVENTS"] = "on"
        FF.reset_tap(self.path)
        app = RecordingApp(b"")
        _, send = asyncio.run(
            drive(LaneCatalogueFilter(app, LANES), "/v1/models", scope_type="websocket"))
        self.assertIs(app.seen_send, send)

    # ── request-side: schema warnings ──────────────────────────────────────
    # The 2026-09-04 outage in miniature: a tool whose array property has no
    # `items`. Gemini rejects it, OpenRouter answers with no headers, and the
    # response-side record can only book the hang against the deployment.
    # The request-side scan is what names the payload.
    BAD_TOOL = {"type": "function", "function": {
        "name": "cdp-toolkit_evaluate_script",
        "parameters": {"type": "object", "properties": {
            "args": {"type": "array", "description": "Positional JSON arguments."}}}}}
    GOOD_TOOL = {"type": "function", "function": {
        "name": "cdp-toolkit_evaluate_script",
        "parameters": {"type": "object", "properties": {
            "args": {"type": "array", "items": {}}}}}}

    def _drive_body(self, body, enabled=True, mw=None, reset=True):
        os.environ["FERRY_EVENTS"] = "on" if enabled else "off"
        if reset:
            FF.reset_tap(self.path if enabled else None)
        app = self._app()
        mw = mw or LaneCatalogueFilter(app, LANES)
        sent = []

        async def send(m):
            sent.append(m)

        reads = []

        async def receive():
            reads.append(1)
            return {"type": "http.request", "body": body, "more_body": False}

        scope = {"type": "http", "path": "/v1/chat/completions",
                 "client": ("127.0.0.1", 5000)}
        asyncio.run(mw(scope, receive, send))
        return app, sent, scope, reads

    def _record(self):
        FF.tap_flush()
        with open(self.path) as fh:
            return json.loads(fh.readline())

    def test_a_request_carrying_a_rejected_tool_shape_is_named_in_its_event(self):
        body = json.dumps({"model": "flash", "messages": [],
                           "tools": [self.BAD_TOOL]}).encode()
        self._drive_body(body)
        rec = self._record()
        self.assertEqual(rec["schema_warnings"], [{
            "tool": "cdp-toolkit_evaluate_script", "path": "args",
            "rule": "array_without_items", "fixed": True}])
        # The response-side attribution is untouched by the request-side scan.
        self.assertEqual(rec["lane"], "flash")
        self.assertEqual(rec["deployment"], "flash-alt-1")

    def test_control_the_same_request_with_items_records_no_warning(self):
        body = json.dumps({"model": "flash", "messages": [],
                           "tools": [self.GOOD_TOOL]}).encode()
        self._drive_body(body)
        self.assertEqual(self._record()["schema_warnings"], [])

    def test_the_scan_runs_with_no_fleets_configured(self):
        # LaneCatalogueFilter(app, LANES) has no fleet state, so before this
        # feature the request body was never read on this path at all. The
        # tap alone is now reason enough to buffer it.
        mw = LaneCatalogueFilter(self._app(), LANES)
        self.assertIsNone(mw.state)
        body = json.dumps({"model": "flash", "tools": [self.BAD_TOOL]}).encode()
        _, _, scope, reads = self._drive_body(body, mw=mw)
        self.assertEqual(len(reads), 1)
        self.assertEqual(scope[FF.SCHEMA_WARNINGS_KEY][0]["path"], "args")

    def test_the_upstream_app_receives_the_patched_body(self):
        # Since 2026-09-04 the scan is also a FIX: the front cannot know which
        # fallback hop litellm will pick, so every request leaves compliant.
        body = json.dumps({"model": "flash", "tools": [self.BAD_TOOL]}).encode()
        app, _, scope, _ = self._drive_body(body)
        msg = asyncio.run(app.seen_receive())
        self.assertNotEqual(msg["body"], body)
        doc = json.loads(msg["body"])
        self.assertEqual(
            doc["tools"][0]["function"]["parameters"]["properties"]["args"]
            ["items"], {})
        self.assertEqual(doc["model"], "flash")
        self.assertFalse(msg.get("more_body"))
        # litellm reads the length off the SCOPE, not off our replayed
        # receive: a stale one truncates the body it just grew.
        headers = dict((bytes(k).lower(), bytes(v))
                       for k, v in scope["headers"])
        self.assertEqual(headers[b"content-length"],
                         str(len(msg["body"])).encode())

    def test_a_clean_request_still_reaches_the_app_byte_identical(self):
        # Control for the patch above: nothing to fix, nothing rewritten, and
        # no content-length recomputation either.
        body = json.dumps({"model": "flash", "tools": [self.GOOD_TOOL]}).encode()
        app, _, scope, _ = self._drive_body(body)
        msg = asyncio.run(app.seen_receive())
        self.assertEqual(msg["body"], body)
        self.assertEqual(scope.get("headers", []), [])

    def test_the_patch_lands_with_the_tap_disabled(self):
        # The record is optional; the fix is not. FERRY_EVENTS is off by
        # default, and the outage it prevents does not care.
        body = json.dumps({"model": "flash", "tools": [self.BAD_TOOL]}).encode()
        app, _, scope, reads = self._drive_body(body, enabled=False)
        self.assertEqual(len(reads), 1)
        self.assertNotIn(FF.SCHEMA_WARNINGS_KEY, scope)
        doc = json.loads(asyncio.run(app.seen_receive())["body"])
        self.assertEqual(
            doc["tools"][0]["function"]["parameters"]["properties"]["args"]
            ["items"], {})

    def test_a_toolless_body_is_not_read_when_the_tap_is_off(self):
        # The pre-tap contract survives for everything the comply pass has no
        # business touching: no tools, no tap, no rewrite.
        body = json.dumps({"model": "flash", "messages": []}).encode()
        app, _, scope, _ = self._drive_body(body, enabled=False)
        self.assertEqual(asyncio.run(app.seen_receive())["body"], body)
        self.assertNotIn(FF.SCHEMA_WARNINGS_KEY, scope)

    def test_the_record_names_the_finding_as_fixed(self):
        body = json.dumps({"model": "flash", "tools": [self.BAD_TOOL]}).encode()
        self._drive_body(body)
        self.assertEqual(self._record()["schema_warnings"], [{
            "tool": "cdp-toolkit_evaluate_script", "path": "args",
            "rule": "array_without_items", "fixed": True}])

    def test_a_non_json_body_records_an_event_with_no_warnings(self):
        self._drive_body(b"\x00not json")
        rec = self._record()
        self.assertEqual(rec["schema_warnings"], [])
        self.assertEqual(rec["lane"], "flash")

    def test_a_raising_comply_pass_costs_the_fix_not_the_request(self):
        # Fail-open, and fail-open to the ORIGINAL BYTES: a pass that blows up
        # halfway must not send a half-patched document upstream.
        body = json.dumps({"model": "flash", "tools": [self.BAD_TOOL]}).encode()
        os.environ["FERRY_EVENTS"] = "on"
        FF.reset_tap(self.path)
        FF._tap().comply_tool_schemas = mock.Mock(side_effect=RuntimeError("boom"))
        app, sent, _, _ = self._drive_body(body, reset=False)
        start, payload = collect(sent)
        self.assertEqual(start["status"], 200)
        self.assertEqual(payload, b"abbccc")
        self.assertEqual(self._record()["schema_warnings"], [])
        self.assertEqual(asyncio.run(app.seen_receive())["body"], body)

    def test_the_byte_stream_is_identical_with_a_scanned_request(self):
        # The rollout gate, re-run with a body worth scanning: tap on and tap
        # off must emit message-for-message the same response.
        body = json.dumps({"model": "flash", "tools": [self.BAD_TOOL]}).encode()
        _, on, _, _ = self._drive_body(body, enabled=True)
        _, off, _, _ = self._drive_body(body, enabled=False)
        self.assertEqual(on, off)


class MainWorkersTest(unittest.TestCase):
    """--workers: the uvicorn worker count and the multiproc metrics dir.

    litellm's /metrics serves a MultiProcessCollector only when
    PROMETHEUS_MULTIPROC_DIR is set (verified litellm 1.97.0). With workers > 1
    and no such dir, each worker answers a scrape with its own private
    counters and the litellm_* dashboards undercount by ~1/N. main() must set
    the dir itself when asked for more than one worker, and leave the
    environment untouched otherwise (single-worker /metrics needs no dir, and
    an unwanted dir would switch litellm to a collector that has nothing to
    collect from one process).

    uvicorn is faked in sys.modules, so no server ever starts and no litellm
    import happens (the app factory is passed as a string).
    """

    def _run_main(self, argv):
        import types
        captured = {}
        fake = types.ModuleType("uvicorn")
        fake.run = lambda *a, **kw: captured.update(kw)
        sys.modules["uvicorn"] = fake
        try:
            # main() also logs which ChatGPT instruction override it exported;
            # swallow it here so this class's subject stays the worker count.
            with mock.patch("sys.stdout", io.StringIO()):
                rc = FF.main(argv)
        finally:
            sys.modules.pop("uvicorn", None)
        return rc, captured

    def setUp(self):
        os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
        os.environ.pop("CONFIG_FILE_PATH", None)
        os.environ.pop(FF.CHATGPT_INSTRUCTIONS_ENV, None)

    def tearDown(self):
        os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
        os.environ.pop("CONFIG_FILE_PATH", None)
        # main() exports this into the REAL environment; never leak it.
        os.environ.pop(FF.CHATGPT_INSTRUCTIONS_ENV, None)

    def test_single_worker_sets_no_multiproc_dir(self):
        rc, captured = self._run_main(["--config", "x.yaml", "--port", "8090"])
        self.assertEqual(rc, 0)
        self.assertEqual(captured["workers"], 1)
        self.assertNotIn("PROMETHEUS_MULTIPROC_DIR", os.environ)

    def test_multiple_workers_pass_through_and_set_the_dir(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            stale = os.path.join(tmp, "ferry-prom-multiproc-9911")
            os.makedirs(stale)
            open(os.path.join(stale, "dead-series.db"), "w").close()
            # gettempdir() caches its first answer, so repoint the cache
            # itself rather than the env var.
            tempfile.tempdir = tmp
            try:
                rc, captured = self._run_main(
                    ["--config", "x.yaml", "--port", "9911", "--workers", "3"])
            finally:
                tempfile.tempdir = None
            self.assertEqual(rc, 0)
            self.assertEqual(captured["workers"], 3)
            d = os.environ["PROMETHEUS_MULTIPROC_DIR"]
            self.assertEqual(d, stale)          # derived per-port under TMPDIR
            self.assertEqual(os.listdir(d), [])  # stale .db files cleared, not merged

    def test_a_preset_multiproc_dir_is_honoured_and_cleared(self):
        with tempfile.TemporaryDirectory() as tmp:
            preset = os.path.join(tmp, "preset-dir")
            os.makedirs(preset)
            open(os.path.join(preset, "dead-series.db"), "w").close()
            os.environ["PROMETHEUS_MULTIPROC_DIR"] = preset
            try:
                rc, captured = self._run_main(
                    ["--config", "x.yaml", "--port", "8090", "--workers", "2"])
                self.assertEqual(rc, 0)
                self.assertEqual(os.environ["PROMETHEUS_MULTIPROC_DIR"], preset)
                self.assertEqual(os.listdir(preset), [])
            finally:
                os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)


class TestFleetDiscovery(unittest.TestCase):
    """A fleet is DISCOVERED from model_name prefixes, never declared."""

    def _write(self, text):
        fd, path = tempfile.mkstemp(suffix=".yaml")
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
        self.addCleanup(os.unlink, path)
        return path

    def test_splits_at_the_first_dot_only(self):
        # A provider string with its own dots must not become a fleet: the
        # split is on the LANE name, and only its first dot.
        path = self._write("""
model_list:
  - model_name: domestic.heavy
    litellm_params: {model: chatgpt/responses/gpt-5.6-sol}
  - model_name: domestic.super-flash
    litellm_params: {model: openrouter/~google/gemini-flash-latest}
  - model_name: international.flash-or
    litellm_params: {model: openrouter/~z-ai/glm-flash-latest}
""")
        self.assertEqual(FF.discover_fleets(path), {
            "domestic": {"heavy": "chatgpt/responses/gpt-5.6-sol",
                         "super-flash": "openrouter/~google/gemini-flash-latest"},
            "international": {"flash-or": "openrouter/~z-ai/glm-flash-latest"},
        })

    def test_a_lane_name_with_two_dots_keeps_the_tail(self):
        path = self._write(
            "model_list:\n"
            "  - {model_name: domestic.gpt-3.5, litellm_params: {model: openai/gpt-3.5-turbo}}\n")
        self.assertEqual(FF.discover_fleets(path),
                         {"domestic": {"gpt-3.5": "openai/gpt-3.5-turbo"}})

    def test_undotted_names_are_ignored(self):
        # local-orch / local-sub are shared and unprefixed: they are not a
        # fleet and must never create one.
        path = self._write("""
model_list:
  - {model_name: local-orch, litellm_params: {model: hosted_vllm/qwen}}
  - {model_name: local-sub, litellm_params: {model: hosted_vllm/qwen-sub}}
""")
        self.assertEqual(FF.discover_fleets(path), {})

    def test_the_first_deployment_wins(self):
        path = self._write("""
model_list:
  - {model_name: domestic.flash, litellm_params: {model: first/one}}
  - {model_name: domestic.flash, litellm_params: {model: second/one}}
""")
        self.assertEqual(FF.discover_fleets(path), {"domestic": {"flash": "first/one"}})

    def test_a_missing_model_string_is_an_empty_value_not_a_crash(self):
        path = self._write("model_list:\n  - {model_name: domestic.flash}\n")
        self.assertEqual(FF.discover_fleets(path), {"domestic": {"flash": ""}})

    def test_missing_file_is_empty_not_an_error(self):
        # Fail-open: no fleets => the resolver is a no-op and every name
        # passes through, exactly as before this feature existed.
        self.assertEqual(FF.discover_fleets("/nonexistent/ferry.yaml"), {})
        self.assertEqual(FF.discover_fleets(""), {})

    def test_unparsable_file_is_empty_not_an_error(self):
        path = self._write("model_list: [oops\n  broken: :\n")
        self.assertEqual(FF.discover_fleets(path), {})

    def test_junk_entries_are_skipped_not_fatal(self):
        path = self._write("""
model_list:
  - "just a string"
  - {model_name: domestic.heavy, litellm_params: {model: chatgpt/x}}
""")
        self.assertEqual(FF.discover_fleets(path), {"domestic": {"heavy": "chatgpt/x"}})


class TestFleetGaps(unittest.TestCase):
    """A fleet missing a cloud lane degrades that lane, not the front door."""

    def test_names_each_missing_cloud_lane(self):
        gaps = FF.fleet_gaps({"domestic": {"heavy": "a", "medium": "m", "flash": "b", "super-flash": "c"},
                              "international": {"heavy": "d"}})
        self.assertEqual(gaps, ["fleet 'international' has no lane 'medium'",
                                "fleet 'international' has no lane 'flash'",
                                "fleet 'international' has no lane 'super-flash'"])

    def test_a_complete_fleet_reports_nothing(self):
        self.assertEqual(FF.fleet_gaps(
            {"domestic": {"heavy": "a", "medium": "m", "flash": "b", "super-flash": "c", "flash-luna": "d"}}), [])

    def test_no_fleets_reports_nothing(self):
        self.assertEqual(FF.fleet_gaps({}), [])


class TestFleetStatePath(unittest.TestCase):
    def test_defaults_beside_the_config(self):
        self.assertEqual(FF.fleet_state_path("/home/x/.config/ferry/litellm.yaml"),
                         "/home/x/.config/ferry/fleets.json")

    def test_the_env_override_wins(self):
        with unittest.mock.patch.dict(
                os.environ, {FF.FLEET_STATE_ENV: "/tmp/other/fleets.json"}):
            self.assertEqual(FF.fleet_state_path("/home/x/.config/ferry/litellm.yaml"),
                             "/tmp/other/fleets.json")

    def test_an_empty_env_value_is_not_an_override(self):
        with unittest.mock.patch.dict(os.environ, {FF.FLEET_STATE_ENV: ""}):
            self.assertEqual(FF.fleet_state_path("/home/x/.config/ferry/litellm.yaml"),
                             "/home/x/.config/ferry/fleets.json")

    def test_an_empty_config_path_puts_the_state_in_the_cwd(self):
        self.assertEqual(FF.fleet_state_path(""), "fleets.json")

FLEETS = {"domestic": {"heavy": "chatgpt/responses/gpt-5.6-sol",
                       "medium": "chatgpt/responses/gpt-5.6-terra",
                       "flash": "openrouter/~google/gemini-flash-latest",
                       "super-flash": "openrouter/~google/gemini-flash-latest"},
          "international": {"heavy": "anthropic/k3",
                            "medium": "zai/glm-5.3",
                            "flash": "zai/glm-5.3-flash",
                            "super-flash": "zai/glm-5.3-flash"}}


class TestFleetState(unittest.TestCase):
    """The file is the truth: four uvicorn workers share it, none owns it."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "fleets.json")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def _state(self):
        return FF.FleetState(self.path, FLEETS)

    def _write(self, text):
        with open(self.path, "w") as handle:
            handle.write(text)

    def test_missing_file_defaults_to_the_first_fleet(self):
        st = self._state()
        self.assertEqual(st.load(), {"default": "domestic", "clients": {}})
        self.assertEqual(st.default(), "domestic")
        self.assertIsNone(st.selection_for("host"))

    def test_missing_file_with_no_fleets_has_an_empty_default(self):
        st = FF.FleetState(self.path, {})
        self.assertEqual(st.load(), {"default": "", "clients": {}})

    def test_reads_an_existing_document(self):
        self._write('{"default": "international", "clients": {"host": "domestic"}}')
        st = self._state()
        self.assertEqual(st.default(), "international")
        self.assertEqual(st.selection_for("host"), "domestic")
        self.assertIsNone(st.selection_for("stephens-laptop"))

    def test_an_unparsable_file_raises_with_the_path(self):
        # Never a silent fall-through to the default: a corrupt state file is
        # an operator problem and has to say which file.
        self._write("{not json")
        with self.assertRaises(FF.FleetStateError) as caught:
            self._state().load()
        self.assertIn(self.path, str(caught.exception))

    def test_a_non_object_document_raises(self):
        self._write("[1, 2]")
        with self.assertRaises(FF.FleetStateError) as caught:
            self._state().load()
        self.assertIn(self.path, str(caught.exception))

    def test_reloads_when_the_mtime_changes(self):
        self._write('{"default": "domestic", "clients": {}}')
        st = self._state()
        self.assertEqual(st.default(), "domestic")
        self._write('{"default": "international", "clients": {}}')
        # Force a distinct mtime: two writes inside one filesystem timestamp
        # tick would otherwise make this test prove nothing.
        stamp = os.stat(self.path).st_mtime + 5
        os.utime(self.path, (stamp, stamp))
        self.assertEqual(st.default(), "international")

    def test_two_instances_sharing_one_file_see_each_others_writes(self):
        # This is the four-workers property. A writes, B reads, no shared
        # memory between them.
        a, b = self._state(), self._state()
        self.assertEqual(b.default(), "domestic")
        a.set_selection("stephens-laptop", "international")
        self.assertEqual(b.selection_for("stephens-laptop"), "international")
        a.set_default("international")
        self.assertEqual(b.default(), "international")

    def test_set_selection_none_clears_the_entry(self):
        st = self._state()
        st.set_selection("host", "international")
        self.assertEqual(st.selection_for("host"), "international")
        doc = st.set_selection("host", None)
        self.assertEqual(doc["clients"], {})
        self.assertIsNone(self._state().selection_for("host"))

    def test_clearing_an_absent_entry_is_not_an_error(self):
        st = self._state()
        self.assertEqual(st.set_selection("nobody", None)["clients"], {})

    def test_a_write_leaves_no_tmp_file_behind(self):
        st = self._state()
        st.set_selection("host", "international")
        st.set_default("domestic")
        self.assertEqual(sorted(os.listdir(self.dir)), ["fleets.json"])

    def test_a_write_creates_the_file_when_it_was_missing(self):
        self.assertFalse(os.path.exists(self.path))
        self._state().set_default("international")
        with open(self.path) as handle:
            self.assertEqual(json.load(handle),
                             {"default": "international", "clients": {}})

    def test_the_document_shape(self):
        st = self._state()
        st.set_selection("host", "international")
        doc = st.document("host")
        self.assertEqual(doc["you"], "host")
        self.assertEqual(doc["fleet"], "international")
        self.assertEqual(doc["default"], "domestic")
        self.assertEqual(doc["fleets"], FLEETS)
        self.assertEqual(doc["clients"], {"host": "international"})
        self.assertEqual(sorted(doc), ["clients", "default", "fleet", "fleets", "you"])

    def test_the_document_falls_back_to_the_default_for_an_unknown_caller(self):
        doc = self._state().document("stephens-laptop")
        self.assertEqual(doc["fleet"], "domestic")
        self.assertEqual(doc["you"], "stephens-laptop")

    def test_a_document_written_by_a_write_is_returned_by_the_write(self):
        st = self._state()
        self.assertEqual(st.set_default("international"),
                         {"default": "international", "clients": {}})


class TestCallerIdentity(unittest.TestCase):
    """Header > loopback 'host' > peer IP, with a control per rank."""

    def test_the_client_header_wins(self):
        self.assertEqual(FF.caller_identity(
            {"client": ("127.0.0.1", 5000)},
            {FF.CLIENT_HEADER: b"stephens-laptop"}), "stephens-laptop")

    def test_control_without_the_header_loopback_is_host(self):
        self.assertEqual(FF.caller_identity({"client": ("127.0.0.1", 5000)}, {}),
                         FF.HOST_IDENTITY)

    def test_an_empty_header_is_absent(self):
        # tailscale serve and an unset {env:FERRY_FLEET} both produce empty
        # header values; empty must never become an identity of its own.
        self.assertEqual(FF.caller_identity({"client": ("127.0.0.1", 5000)},
                                            {FF.CLIENT_HEADER: b"   "}),
                         FF.HOST_IDENTITY)

    def test_control_off_host_without_the_header_is_the_peer_ip(self):
        self.assertEqual(FF.caller_identity({"client": ("192.168.1.50", 5000)}, {}),
                         "192.168.1.50")

    def test_ipv6_loopback_is_host(self):
        self.assertEqual(FF.caller_identity({"client": ("::1", 5000)}, {}),
                         FF.HOST_IDENTITY)

    def test_no_peer_at_all_is_the_empty_string(self):
        self.assertEqual(FF.caller_identity({}, {}), "")


class TestResolveModel(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "fleets.json")
        with open(self.path, "w") as handle:
            handle.write('{"default": "domestic", "clients": {"host": "international"}}')
        self.state = FF.FleetState(self.path, FLEETS)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    # rank 1: an explicit fleet prefix
    def test_an_explicit_fleet_lane_passes_through(self):
        self.assertEqual(
            FF.resolve_model("international.flash-or", "domestic", "host", self.state),
            "international.flash-or")

    def test_control_a_dotted_name_with_an_unknown_prefix_is_not_a_fleet(self):
        # gpt-3.5-turbo has a dot and is not a fleet lane; it must fall through
        # to the "not a cloud lane" rule and pass through untouched, never 400.
        self.assertEqual(FF.resolve_model("gpt-3.5-turbo", "", "host", self.state),
                         "gpt-3.5-turbo")

    # rank 2: local lanes
    def test_local_lanes_are_untouched(self):
        for lane in ("local-orch", "local-sub"):
            self.assertEqual(FF.resolve_model(lane, "domestic", "host", self.state), lane)

    # rank 3: the header
    def test_the_header_beats_the_sticky_selection(self):
        self.assertEqual(FF.resolve_model("heavy", "domestic", "host", self.state),
                         "domestic.heavy")

    def test_control_no_header_uses_the_sticky_selection(self):
        self.assertEqual(FF.resolve_model("heavy", "", "host", self.state),
                         "international.heavy")

    def test_an_empty_header_is_absent(self):
        self.assertEqual(FF.resolve_model("heavy", "   ", "host", self.state),
                         "international.heavy")

    # rank 5: the default
    def test_an_unknown_caller_gets_the_default(self):
        self.assertEqual(FF.resolve_model("flash", "", "stephens-laptop", self.state),
                         "domestic.flash")

    def test_control_a_known_caller_does_not(self):
        self.assertEqual(FF.resolve_model("flash", "", "host", self.state),
                         "international.flash")

    # the legacy names
    def test_legacy_names_resolve_as_heavy(self):
        for legacy in ("orch", "orchestrator"):
            self.assertEqual(FF.resolve_model(legacy, "domestic", "host", self.state),
                             "domestic.heavy")

    def test_generic_light_tiers_resolve_as_flash_lanes(self):
        for alias, lane in (("light", "flash"), ("super-light", "super-flash")):
            self.assertEqual(FF.resolve_model(alias, "domestic", "host", self.state),
                             "domestic." + lane)
            self.assertEqual(FF.resolve_model(alias, "international", "host", self.state),
                             "international." + lane)
            # no header: the host's sticky selection ("international") wins
            self.assertEqual(FF.resolve_model(alias, "", "host", self.state),
                             "international." + lane)
            # no selection: the host-wide default
            self.assertEqual(FF.resolve_model(alias, "", "stephens-laptop", self.state),
                             "domestic." + lane)

    def test_a_fleet_qualified_alias_passes_through_like_qualified_orch(self):
        for name in ("domestic.light", "domestic.super-light", "domestic.orch"):
            self.assertEqual(FF.resolve_model(name, "international", "host", self.state), name)

    def test_near_miss_alias_names_are_untouched(self):
        for name in ("lights", "super_light", "Light", "medium-light"):
            self.assertEqual(FF.resolve_model(name, "domestic", "host", self.state), name)

    # pass-through
    def test_an_unknown_name_is_untouched(self):
        # litellm 404s it exactly as it does today: the resolver never invents
        # a lane for a name it does not recognise.
        self.assertEqual(FF.resolve_model("gpt-4o", "", "host", self.state), "gpt-4o")

    def test_an_empty_model_is_untouched(self):
        self.assertEqual(FF.resolve_model("", "", "host", self.state), "")

    def test_with_no_fleets_the_resolver_is_a_no_op(self):
        # Pre-fleets config: no dotted names, nothing is rewritten and
        # nothing raises, whatever the header or sticky selection says.
        state = FF.FleetState(self.path, {})
        for name in ("heavy", "orch", "flash", "light", "super-light", "local-orch", "anything"):
            self.assertEqual(FF.resolve_model(name, "domestic", "host", state), name)

    # errors
    def test_an_unknown_header_fleet_raises_with_the_list(self):
        with self.assertRaises(FF.ResolveError) as caught:
            FF.resolve_model("heavy", "nope", "host", self.state)
        self.assertEqual(caught.exception.args[0],
                         "unknown fleet 'nope'; fleets: domestic, international")

    def test_a_stale_sticky_selection_raises_and_never_falls_through(self):
        with open(self.path, "w") as handle:
            handle.write('{"default": "domestic", "clients": {"host": "gone"}}')
        stamp = os.stat(self.path).st_mtime + 5
        os.utime(self.path, (stamp, stamp))
        with self.assertRaises(FF.ResolveError) as caught:
            FF.resolve_model("heavy", "", "host", self.state)
        self.assertEqual(caught.exception.args[0],
                         "unknown fleet 'gone'; fleets: domestic, international")

    def test_a_fleet_missing_the_lane_raises(self):
        state = FF.FleetState(self.path, {"domestic": {"heavy": "a"},
                                          "international": {"heavy": "b"}})
        with self.assertRaises(FF.ResolveError) as caught:
            FF.resolve_model("flash", "domestic", "host", state)
        self.assertEqual(caught.exception.args[0],
                         "fleet 'domestic' has no lane 'flash'")


class TestRewriteBodyModel(unittest.TestCase):
    def test_replaces_the_model_and_keeps_every_other_key(self):
        out = FF.rewrite_body_model(
            json.dumps({"model": "heavy", "messages": [{"role": "user", "content": "hi"}],
                        "stream": True}).encode(),
            "international.heavy")
        doc = json.loads(out)
        self.assertEqual(doc["model"], "international.heavy")
        self.assertEqual(doc["messages"], [{"role": "user", "content": "hi"}])
        self.assertIs(doc["stream"], True)

    def test_uses_compact_separators(self):
        out = FF.rewrite_body_model(b'{"model": "heavy", "n": 1}', "domestic.heavy")
        self.assertEqual(out, b'{"model":"domestic.heavy","n":1}')

    def test_returns_bytes(self):
        self.assertIsInstance(FF.rewrite_body_model(b'{"model":"heavy"}', "domestic.heavy"),
                              bytes)

    def test_unicode_survives_the_round_trip(self):
        out = FF.rewrite_body_model(
            json.dumps({"model": "heavy", "q": "naïve — ok"}).encode(), "domestic.heavy")
        self.assertEqual(json.loads(out)["q"], "naïve — ok")


class TestSynthesizeCatalogue(unittest.TestCase):
    """Bare lane names are synthesized from the caller's resolved fleet."""

    PUBLIC = frozenset({"domestic.heavy", "domestic.flash", "domestic.super-flash",
                        "international.heavy", "international.flash",
                        "local-orch", "local-sub"})

    def _payload(self, *names):
        return json.dumps({"object": "list",
                           "data": [{"id": n, "object": "model", "owned_by": "ferry"}
                                    for n in names]}).encode()

    def test_prepends_one_bare_entry_per_public_cloud_lane_of_the_fleet(self):
        out = FF.synthesize_catalogue(
            self._payload("domestic.heavy", "domestic.flash", "domestic.super-flash",
                          "domestic.flash-luna", "international.heavy",
                          "international.flash", "local-orch", "local-sub"),
            self.PUBLIC, FLEETS, "domestic")
        self.assertEqual(ids(out)[:3], ["heavy", "flash", "super-flash"])
        self.assertNotIn("domestic.flash-luna", ids(out))
        self.assertIn("domestic.heavy", ids(out))
        self.assertIn("local-orch", ids(out))

    def test_control_the_other_fleet_synthesizes_only_its_own_public_lanes(self):
        # international.super-flash is NOT public here, so no bare
        # "super-flash" may appear for a caller on international.
        out = FF.synthesize_catalogue(
            self._payload("domestic.heavy", "international.heavy", "international.flash",
                          "international.super-flash", "local-orch"),
            self.PUBLIC, FLEETS, "international")
        self.assertEqual(ids(out)[:2], ["heavy", "flash"])
        self.assertNotIn("super-flash", ids(out))
        self.assertNotIn("international.super-flash", ids(out))

    def test_a_bare_entry_copies_the_source_entry_with_the_id_replaced(self):
        out = FF.synthesize_catalogue(
            self._payload("domestic.heavy", "local-orch"), self.PUBLIC, FLEETS, "domestic")
        entry = next(e for e in json.loads(out)["data"] if e["id"] == "heavy")
        self.assertEqual(entry, {"id": "heavy", "object": "model", "owned_by": "ferry"})

    def test_a_lane_absent_from_the_upstream_body_is_not_invented(self):
        out = FF.synthesize_catalogue(
            self._payload("domestic.heavy", "local-orch"), self.PUBLIC, FLEETS, "domestic")
        self.assertEqual(ids(out), ["heavy", "domestic.heavy", "local-orch"])

    def test_an_unknown_fleet_synthesizes_nothing_but_still_filters(self):
        out = FF.synthesize_catalogue(
            self._payload("domestic.heavy", "domestic.flash-luna"),
            self.PUBLIC, FLEETS, "nope")
        self.assertEqual(ids(out), ["domestic.heavy"])

    def test_empty_public_set_returns_none(self):
        self.assertIsNone(FF.synthesize_catalogue(
            self._payload("domestic.heavy"), frozenset(), FLEETS, "domestic"))

    def test_non_json_returns_none(self):
        self.assertIsNone(FF.synthesize_catalogue(
            b"<html>gateway timeout</html>", self.PUBLIC, FLEETS, "domestic"))

    def test_unexpected_shape_returns_none(self):
        self.assertIsNone(FF.synthesize_catalogue(
            json.dumps({"error": "nope"}).encode(), self.PUBLIC, FLEETS, "domestic"))
        self.assertIsNone(FF.synthesize_catalogue(
            json.dumps([1, 2]).encode(), self.PUBLIC, FLEETS, "domestic"))

    def test_would_empty_a_populated_catalogue_returns_none(self):
        self.assertIsNone(FF.synthesize_catalogue(
            self._payload("a", "b"), self.PUBLIC, FLEETS, "domestic"))

    def test_nothing_to_do_returns_none(self):
        # Every entry public and nothing to synthesize: hand back the upstream
        # bytes rather than re-serializing them.
        self.assertIsNone(FF.synthesize_catalogue(
            self._payload("local-orch", "local-sub"), self.PUBLIC, FLEETS, "nope"))


class TestBearerOk(unittest.TestCase):
    def test_no_master_key_lets_everything_through(self):
        with unittest.mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("LITELLM_MASTER_KEY", None)
            self.assertTrue(FF._bearer_ok({}))

    def test_an_empty_master_key_lets_everything_through(self):
        with unittest.mock.patch.dict(os.environ, {"LITELLM_MASTER_KEY": ""}):
            self.assertTrue(FF._bearer_ok({}))

    def test_a_master_key_requires_the_matching_bearer(self):
        with unittest.mock.patch.dict(os.environ, {"LITELLM_MASTER_KEY": "sk-ferry"}):
            self.assertTrue(FF._bearer_ok({b"authorization": b"Bearer sk-ferry"}))
            self.assertFalse(FF._bearer_ok({b"authorization": b"Bearer wrong"}))
            self.assertFalse(FF._bearer_ok({b"authorization": b"sk-ferry"}))
            self.assertFalse(FF._bearer_ok({}))

    def test_the_bearer_scheme_is_case_insensitive(self):
        with unittest.mock.patch.dict(os.environ, {"LITELLM_MASTER_KEY": "sk-ferry"}):
            self.assertTrue(FF._bearer_ok({b"authorization": b"bearer sk-ferry"}))


# ── fleets ───────────────────────────────────────────────────────────────────
# The middleware gains one job on the hot path: rewrite the request body's
# `model` from a bare lane name to `<fleet>.<lane>`. The property that must
# survive is the one at the top of this file — the wrapped app still receives
# the caller's ORIGINAL `send` by identity. Only `receive` is ever wrapped, and
# only after the body has already been fully buffered, so nothing on the
# RESPONSE path (a streamed token) passes through new Python.
#
# This task reuses the module-level `FLEETS` constant Task 2 already added to
# this test file; it is not redefined here.


class BodyApp:
    """An ASGI app that drains `receive` and records the exact bytes it saw."""

    def __init__(self):
        self.body = None
        self.more = []
        self.scope = None
        self.seen_send = None
        self.seen_receive = None
        self.calls = 0

    async def __call__(self, scope, receive, send):
        self.calls += 1
        self.scope = scope
        self.seen_send = send
        self.seen_receive = receive
        buf = b""
        while True:
            msg = await receive()
            buf += msg.get("body", b"")
            self.more.append(bool(msg.get("more_body")))
            if not msg.get("more_body"):
                break
        self.body = buf
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b"{}",
                    "more_body": False})


class FleetHarness(unittest.TestCase):
    """Base: a real FleetState over a real temp fleets.json."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ferry-fleets-")
        self.state_path = os.path.join(self.dir, "fleets.json")
        with open(self.state_path, "w") as handle:
            json.dump({"default": "domestic", "clients": {}}, handle)
        self.state = FF.FleetState(self.state_path, FLEETS)
        # No strip wrapper: these tests are about `receive`, and the strip
        # wraps `send`, which would mask the identity assertion.
        os.environ["FERRY_STRIP_HEADERS"] = "0"

    def tearDown(self):
        os.environ.pop("FERRY_STRIP_HEADERS", None)
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def write_state(self, doc):
        with open(self.state_path, "w") as handle:
            json.dump(doc, handle)
        # Guarantee a distinct mtime_ns even on a coarse clock.
        st = os.stat(self.state_path)
        os.utime(self.state_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    def mw(self, app, state="use", public=frozenset()):
        return LaneCatalogueFilter(
            app, public, fleets=FLEETS,
            state=self.state if state == "use" else state)

    def drive_body(self, mw, path, raw, headers=None, client=("127.0.0.1", 5000)):
        """Send one request with `raw` as the body. Returns the sent messages."""
        scope = {"type": "http", "path": path, "method": "POST",
                 "client": client,
                 "headers": list(headers or [])}
        msgs = [{"type": "http.request", "body": raw, "more_body": False}]
        sent = []

        async def receive():
            return msgs.pop(0) if msgs else {
                "type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)

        asyncio.run(mw(scope, receive, send))
        return scope, sent


class TestFleetMiddleware(FleetHarness):
    def test_medium_uses_each_fleet_selection_on_both_inference_routes(self):
        for fleet in FLEETS:
            for path in ("/v1/chat/completions", "/v1/responses"):
                for selection in ("default", "sticky", "header"):
                    with self.subTest(fleet=fleet, path=path, selection=selection):
                        self.write_state({"default": fleet if selection == "default" else "domestic",
                                          "clients": {"host": fleet} if selection == "sticky" else {}})
                        # the host (loopback, headerless): only it may leave domestic
                        headers = []
                        if selection == "header":
                            headers.append((b"x-ferry-fleet", fleet.encode()))
                        app = BodyApp()
                        raw = json.dumps({"model": "medium", "input": "hello"}).encode()
                        _, sent = self.drive_body(self.mw(app), path, raw, headers=headers)
                        self.assertEqual(collect(sent)[0]["status"], 200)
                        self.assertEqual(json.loads(app.body),
                                         {"model": fleet + ".medium", "input": "hello"})

    def test_explicit_medium_fleet_names_override_selection_unchanged(self):
        for fleet in FLEETS:
            with self.subTest(fleet=fleet):
                app = BodyApp()
                raw = json.dumps({"model": fleet + ".medium"}).encode()
                self.drive_body(self.mw(app), "/v1/chat/completions", raw,
                                headers=[(b"x-ferry-fleet", b"no-such-fleet")])
                self.assertEqual(app.body, raw)

    def test_old_fleets_keep_existing_lanes_and_report_only_missing_medium(self):
        old_fleets = {fleet: {lane: model for lane, model in lanes.items() if lane != "medium"}
                      for fleet, lanes in FLEETS.items()}
        state = FF.FleetState(self.state_path, old_fleets)
        gaps = FF.log_fleet_gaps(old_fleets, stream=io.StringIO())
        self.assertEqual(gaps, ["fleet %r has no lane 'medium'" % fleet for fleet in old_fleets])
        for fleet in old_fleets:
            for lane in ("heavy", "medium", "flash", "super-flash"):
                with self.subTest(fleet=fleet, lane=lane):
                    app = BodyApp()
                    mw = LaneCatalogueFilter(app, frozenset(), fleets=old_fleets, state=state)
                    _, sent = self.drive_body(mw, "/v1/chat/completions",
                                              json.dumps({"model": lane}).encode(),
                                              headers=[(b"x-ferry-fleet", fleet.encode())])
                    start, payload = collect(sent)
                    if lane == "medium":
                        self.assertEqual(start["status"], 400)
                        self.assertEqual(json.loads(payload)["error"]["message"],
                                         "fleet %r has no lane 'medium'" % fleet)
                    else:
                        self.assertEqual(start["status"], 200)
                        self.assertEqual(json.loads(app.body)["model"], fleet + "." + lane)

    def test_state_none_is_byte_identical_passthrough(self):
        # THE compatibility guarantee: with no fleets in the config the
        # middleware behaves exactly as it did before this feature.
        raw = json.dumps({"model": "heavy", "messages": []}).encode()
        app = BodyApp()
        self.drive_body(self.mw(app, state=None), "/v1/chat/completions", raw)
        self.assertEqual(app.body, raw)

    def test_control_state_set_rewrites_the_same_request(self):
        # The control for the test above: identical input, state set, body moves.
        raw = json.dumps({"model": "heavy", "messages": []}).encode()
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        self.assertEqual(json.loads(app.body)["model"], "domestic.heavy")

    def test_the_wrapped_app_still_gets_the_original_send(self):
        # The file's headline property, re-asserted WITH state set: we wrap
        # `receive`, never `send`.
        raw = json.dumps({"model": "heavy"}).encode()
        app = BodyApp()
        scope = {"type": "http", "path": "/v1/chat/completions", "method": "POST",
                 "client": ("127.0.0.1", 5000), "headers": []}
        msgs = [{"type": "http.request", "body": raw, "more_body": False}]
        sent = []

        async def receive():
            return msgs.pop(0) if msgs else {
                "type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)

        asyncio.run(self.mw(app)(scope, receive, send))
        self.assertIs(app.seen_send, send)
        self.assertIsNot(app.seen_receive, receive)

    def test_header_beats_sticky_and_default(self):
        # Host only: a non-host caller naming international is a 403 (see
        # lib/ferry-clientlock.test.py), so the precedence is a host property.
        self.write_state({"default": "domestic", "clients": {"host": "domestic"}})
        raw = json.dumps({"model": "flash"}).encode()
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw, headers=[
            (b"x-ferry-fleet", b"international")])
        self.assertEqual(json.loads(app.body)["model"], "international.flash")

    def test_control_no_header_falls_to_sticky(self):
        self.write_state({"default": "domestic", "clients": {"host": "international"}})
        raw = json.dumps({"model": "flash"}).encode()
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw, headers=[])
        self.assertEqual(json.loads(app.body)["model"], "international.flash")

    def test_control_no_sticky_falls_to_default(self):
        self.write_state({"default": "international", "clients": {}})
        raw = json.dumps({"model": "flash"}).encode()
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw, headers=[])
        self.assertEqual(json.loads(app.body)["model"], "international.flash")

    def test_an_empty_fleet_header_is_absent_not_an_error(self):
        raw = json.dumps({"model": "flash"}).encode()
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw, headers=[
            (b"x-ferry-fleet", b"")])
        self.assertEqual(json.loads(app.body)["model"], "domestic.flash")

    def test_a_loopback_peer_is_the_host_identity(self):
        self.write_state({"default": "domestic", "clients": {"host": "international"}})
        raw = json.dumps({"model": "heavy"}).encode()
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw,
                        client=("127.0.0.1", 5000))
        self.assertEqual(json.loads(app.body)["model"], "international.heavy")

    def test_unknown_fleet_is_a_400_that_names_the_fleets(self):
        raw = json.dumps({"model": "heavy"}).encode()
        app = BodyApp()
        _, sent = self.drive_body(self.mw(app), "/v1/chat/completions", raw,
                                  headers=[(b"x-ferry-fleet", b"nope")])
        start, payload = collect(sent)
        self.assertEqual(start["status"], 400)
        doc = json.loads(payload)
        self.assertEqual(doc["error"]["type"], "ferry_fleet")
        self.assertIn("unknown fleet 'nope'", doc["error"]["message"])
        self.assertIn("domestic", doc["error"]["message"])
        self.assertIn("international", doc["error"]["message"])
        self.assertEqual(app.calls, 0)   # litellm never saw it
        # The wire format is part of the spec, not an accident of _reply.
        self.assertEqual(
            payload,
            b'{"error": {"message": "unknown fleet \'nope\'; fleets: '
            b'domestic, international", "type": "ferry_fleet"}}')

    def test_content_length_is_replaced_to_match_the_new_body(self):
        raw = json.dumps({"model": "heavy", "messages": []}).encode()
        app = BodyApp()
        scope, _ = self.drive_body(
            self.mw(app), "/v1/chat/completions", raw,
            headers=[(b"content-type", b"application/json"),
                     (b"content-length", str(len(raw)).encode())])
        lengths = [v for k, v in scope["headers"] if k.lower() == b"content-length"]
        self.assertEqual(lengths, [str(len(app.body)).encode()])
        self.assertNotEqual(len(app.body), len(raw))
        self.assertIn((b"content-type", b"application/json"), scope["headers"])

    def test_transfer_encoding_is_dropped_when_the_body_is_rewritten(self):
        # After buffering, the request is no longer chunked: leaving
        # transfer-encoding beside a fresh content-length is an invalid pair.
        raw = json.dumps({"model": "heavy", "messages": []}).encode()
        app = BodyApp()
        scope, _ = self.drive_body(
            self.mw(app), "/v1/chat/completions", raw,
            headers=[(b"content-type", b"application/json"),
                     (b"transfer-encoding", b"chunked")])
        names = [k.lower() for k, _v in scope["headers"]]
        self.assertNotIn(b"transfer-encoding", names)
        lengths = [v for k, v in scope["headers"] if k.lower() == b"content-length"]
        self.assertEqual(lengths, [str(len(app.body)).encode()])

    def test_control_transfer_encoding_survives_an_untouched_body(self):
        # The control: same headers, a model that resolves to itself, so the
        # scope is not rewritten at all.
        raw = json.dumps({"model": "local-orch"}).encode()
        app = BodyApp()
        scope, _ = self.drive_body(
            self.mw(app), "/v1/chat/completions", raw,
            headers=[(b"content-type", b"application/json"),
                     (b"transfer-encoding", b"chunked")])
        self.assertEqual(app.body, raw)
        self.assertIn((b"transfer-encoding", b"chunked"), scope["headers"])

    def test_a_non_json_body_is_replayed_byte_identical(self):
        raw = b"<html>not json at all</html>"
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        self.assertEqual(app.body, raw)

    def test_a_model_less_json_body_is_replayed_byte_identical(self):
        raw = b'{"messages": [], "stream":   true}'
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        self.assertEqual(app.body, raw)          # whitespace and all

    def test_a_non_string_model_is_replayed_byte_identical(self):
        raw = b'{"model": 7}'
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        self.assertEqual(app.body, raw)

    def test_a_local_lane_passes_through_untouched(self):
        raw = json.dumps({"model": "local-orch"}).encode()
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        self.assertEqual(app.body, raw)

    def test_an_already_prefixed_model_passes_through_untouched(self):
        raw = json.dumps({"model": "international.flash-or"}).encode()
        app = BodyApp()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        self.assertEqual(app.body, raw)

    def test_legacy_orchestrator_resolves_to_heavy(self):
        for name in ("orch", "orchestrator"):
            app = BodyApp()
            self.drive_body(self.mw(app), "/v1/chat/completions",
                            json.dumps({"model": name}).encode())
            self.assertEqual(json.loads(app.body)["model"], "domestic.heavy", name)

    def test_generic_light_tiers_resolve_to_flash_lanes(self):
        for name, want in (("light", "domestic.flash"),
                           ("super-light", "domestic.super-flash")):
            app = BodyApp()
            self.drive_body(self.mw(app), "/v1/chat/completions",
                            json.dumps({"model": name}).encode())
            self.assertEqual(json.loads(app.body)["model"], want, name)

    def test_messages_and_responses_paths_are_rewritten_too(self):
        for path in ("/v1/messages", "/v1/responses", "/chat/completions"):
            app = BodyApp()
            self.drive_body(self.mw(app), path,
                            json.dumps({"model": "flash"}).encode())
            self.assertEqual(json.loads(app.body)["model"], "domestic.flash", path)

    def test_a_chunked_request_body_is_reassembled_and_replayed_once(self):
        raw = json.dumps({"model": "heavy"}).encode()
        half = len(raw) // 2
        msgs = [{"type": "http.request", "body": raw[:half], "more_body": True},
                {"type": "http.request", "body": raw[half:], "more_body": False}]
        app = BodyApp()
        sent = []

        async def receive():
            return msgs.pop(0) if msgs else {
                "type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)

        asyncio.run(self.mw(app)({
            "type": "http", "path": "/v1/chat/completions", "method": "POST",
            "client": ("127.0.0.1", 5000), "headers": []}, receive, send))
        self.assertEqual(json.loads(app.body)["model"], "domestic.heavy")
        self.assertEqual(app.more, [False])      # one chunk, not two

    def test_the_fleet_rewrite_and_the_schema_patch_compose(self):
        # Both edits land on the SAME parsed document and are serialized once:
        # the model is fleet-qualified AND the array property gains `items`.
        bad = {"type": "function", "function": {
            "name": "evaluate_script", "parameters": {
                "type": "object",
                "properties": {"args": {"type": "array"}}}}}
        raw = json.dumps({"model": "heavy", "messages": [],
                          "tools": [bad]}).encode()
        app = BodyApp()
        scope, _ = self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        doc = json.loads(app.body)
        self.assertEqual(doc["model"], "domestic.heavy")
        self.assertEqual(
            doc["tools"][0]["function"]["parameters"]["properties"]["args"]
            ["items"], {})
        self.assertEqual(app.more, [False])      # one chunk, one serialization
        headers = dict((bytes(k).lower(), bytes(v)) for k, v in scope["headers"])
        self.assertEqual(headers[b"content-length"],
                         str(len(app.body)).encode())

    def test_the_schema_patch_alone_still_recomputes_content_length(self):
        # Control: fleet rewrite is a no-op (already qualified), so only the
        # schema patch moves the bytes — and the length must follow it.
        bad = {"type": "function", "function": {
            "name": "t", "parameters": {"type": "array"}}}
        raw = json.dumps({"model": "domestic.heavy", "tools": [bad]}).encode()
        app = BodyApp()
        scope, _ = self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        doc = json.loads(app.body)
        self.assertEqual(doc["model"], "domestic.heavy")
        self.assertEqual(doc["tools"][0]["function"]["parameters"]["items"], {})
        headers = dict((bytes(k).lower(), bytes(v)) for k, v in scope["headers"])
        self.assertEqual(headers[b"content-length"],
                         str(len(app.body)).encode())

    def test_a_non_inference_path_is_not_body_read(self):
        # /health must never be buffered: it is polled every few seconds.
        app = BodyApp()
        scope = {"type": "http", "path": "/health/liveliness", "method": "GET",
                 "client": ("127.0.0.1", 5000), "headers": []}
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)

        asyncio.run(self.mw(app)(scope, receive, send))
        self.assertIs(app.seen_receive, receive)

    def _corrupt_state(self):
        with open(self.state_path, "w") as handle:
            handle.write("{ this is not json")
        st = os.stat(self.state_path)
        os.utime(self.state_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))

    def test_a_corrupt_state_file_serves_the_first_fleet(self):
        # Spec §4 rules out the silent fall-through: after the §8 migration
        # there is no bare `heavy` deployment, so passing `heavy` through would
        # 400 every cloud request on every worker. The first discovered fleet
        # is exactly what a MISSING file means, so serving it is deterministic.
        self._corrupt_state()
        raw = json.dumps({"model": "heavy"}).encode()
        app = BodyApp()
        # The warner is patched out only to keep the suite's output clean; that
        # it FIRES on this path is asserted by test_the_fail_open_path_warns.
        with unittest.mock.patch.object(FF, "_fleet_warn"):
            _, sent = self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        self.assertEqual(app.body, b'{"model":"domestic.heavy"}')
        self.assertEqual(collect(sent)[0]["status"], 200)

    def test_a_valid_state_file_serves_the_sticky_fleet_not_the_first(self):
        # Control for the corrupt case above: with a READABLE file the sticky
        # selection wins, and it is deliberately NOT the first fleet, so the
        # two outcomes cannot be confused.
        self.write_state({"default": "international", "clients": {}})
        raw = json.dumps({"model": "heavy"}).encode()
        app = BodyApp()
        with unittest.mock.patch.object(FF, "_fleet_warn") as warn:
            self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        warn.assert_not_called()
        self.assertEqual(app.body, b'{"model":"international.heavy"}')

    def test_the_fail_open_path_warns(self):
        # Degrading must not be SILENT: a permanently broken fleets.json
        # would otherwise reroute every client with no signal at all.
        self._corrupt_state()
        raw = json.dumps({"model": "heavy"}).encode()
        app = BodyApp()
        with unittest.mock.patch.object(FF, "_fleet_warn") as warn:
            self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        self.assertEqual(warn.call_count, 1)
        self.assertIsInstance(warn.call_args[0][0], FF.FleetStateError)


class KimiLikeResponsesApp:
    """Mock litellm-over-Kimi for /v1/responses, shaped on the 2026-09-30 capture.

    With a hosted `web_search` tool in the request, Kimi's Anthropic endpoint
    streams a `server_tool_use` block with no `id`; litellm's chunk_parser
    raises KeyError('id') and the proxy ends the SSE with a bare error line —
    no `response.completed`, which Codex reports as "stream closed before
    response.completed". Without the tool the stream completes normally."""

    def __init__(self):
        self.body = None

    async def __call__(self, scope, receive, send):
        buf = b""
        while True:
            msg = await receive()
            buf += msg.get("body", b"")
            if not msg.get("more_body"):
                break
        self.body = buf
        doc = json.loads(buf)
        hosted = any(isinstance(t, dict) and str(t.get("type", "")).startswith("web_search")
                     for t in doc.get("tools") or [])
        events = [{"type": "response.created", "response": {"status": "in_progress"}},
                  {"type": "response.output_text.delta", "delta": "Search results for query: "}]
        if hosted:
            events.append({"error": {"message": "litellm.APIConnectionError: 'id'",
                                     "type": None, "code": "500"}})
        else:
            events.append({"type": "response.completed",
                           "response": {"status": "completed"}})
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")]})
        for ev in events:
            await send({"type": "http.response.body", "more_body": True,
                        "body": ("data: %s\n\n" % json.dumps(ev)).encode()})
        await send({"type": "http.response.body", "body": b"", "more_body": False})


# The tool mix Codex 0.158 sends on every /v1/responses turn (names trimmed).
CODEX_TOOLS = [
    {"type": "function", "name": "exec_command", "parameters": {"type": "object"}},
    {"type": "function", "name": "write_stdin", "parameters": {"type": "object"}},
    {"type": "namespace", "name": "multi_agent_v1", "tools": []},
    {"type": "web_search"},
]


class TestHostedSearchOnMessagesLanes(FleetHarness):
    """Codex's hosted `web_search` must never reach a Messages-dialect lane."""

    MESSAGES = frozenset({"international.heavy"})   # FLEETS: anthropic/k3

    def mw_with(self, app, messages_lanes):
        return LaneCatalogueFilter(app, frozenset(), fleets=FLEETS,
                                   state=self.state, messages_lanes=messages_lanes)

    def codex_turn(self, app, messages_lanes, fleet="international",
                   path="/v1/responses", tools=None):
        raw = json.dumps({"model": "heavy", "stream": True, "input": "hi",
                          "instructions": "x" * 40000,
                          "tools": CODEX_TOOLS if tools is None else tools,
                          "tool_choice": "auto"}).encode()
        scope, sent = self.drive_body(
            self.mw_with(app, messages_lanes), path, raw,
            headers=[(b"x-ferry-fleet", fleet.encode()),
                     (b"content-length", str(len(raw)).encode())])
        return raw, scope, sent

    def test_control_without_the_fix_the_stream_never_completes(self):
        # Proves the mock reproduces the outage: same request, no messages
        # lanes known (the pre-fix front), and response.completed is missing.
        app = KimiLikeResponsesApp()
        _, _, sent = self.codex_turn(app, frozenset())
        self.assertNotIn(b"response.completed", collect(sent)[1])
        self.assertIn(b"'id'", collect(sent)[1])

    def test_a_codex_turn_on_a_messages_lane_completes(self):
        app = KimiLikeResponsesApp()
        _, scope, sent = self.codex_turn(app, self.MESSAGES)
        start, payload = collect(sent)
        self.assertEqual(start["status"], 200)
        self.assertIn(b'"type": "response.completed"', payload)
        doc = json.loads(app.body)
        self.assertEqual(doc["model"], "international.heavy")
        self.assertEqual([t.get("name") for t in doc["tools"]],
                         ["exec_command", "write_stdin", "multi_agent_v1"])
        self.assertEqual(doc["tool_choice"], "auto")
        headers = dict((bytes(k).lower(), bytes(v)) for k, v in scope["headers"])
        self.assertEqual(headers[b"content-length"], str(len(app.body)).encode())

    def test_a_responses_native_lane_keeps_hosted_search(self):
        # domestic.heavy is chatgpt/responses/* in FLEETS: the tool runs
        # upstream there and must survive.
        app = KimiLikeResponsesApp()
        self.codex_turn(app, self.MESSAGES, fleet="domestic")
        doc = json.loads(app.body)
        self.assertEqual(doc["model"], "domestic.heavy")
        self.assertIn({"type": "web_search"}, doc["tools"])

    def test_chat_completions_on_a_messages_lane_is_untouched(self):
        app = BodyApp()
        raw = json.dumps({"model": "international.heavy",
                          "tools": [{"type": "web_search"}]}).encode()
        mw = self.mw_with(app, self.MESSAGES)
        self.drive_body(mw, "/v1/chat/completions", raw)
        self.assertEqual(app.body, raw)

    def test_dropping_the_only_tool_drops_tool_choice_too(self):
        app = KimiLikeResponsesApp()
        self.codex_turn(app, self.MESSAGES, tools=[{"type": "web_search_preview"}])
        doc = json.loads(app.body)
        self.assertNotIn("tools", doc)
        self.assertNotIn("tool_choice", doc)

    def test_a_forced_hosted_search_choice_falls_back_to_auto(self):
        doc = {"tools": [{"type": "web_search"}, {"type": "function", "name": "f"}],
               "tool_choice": {"type": "web_search"}}
        found = FF.strip_hosted_search(doc)
        self.assertEqual(doc["tool_choice"], "auto")
        self.assertEqual(found, [{"tool": "web_search", "path": "(root)",
                                  "rule": FF.HOSTED_SEARCH_RULE, "fixed": True}])

    def test_strip_is_a_noop_without_hosted_tools(self):
        doc = {"tools": [{"type": "function", "name": "f"}], "tool_choice": "auto"}
        before = json.dumps(doc)
        self.assertEqual(FF.strip_hosted_search(doc), [])
        self.assertEqual(json.dumps(doc), before)
        self.assertEqual(FF.strip_hosted_search("not a dict"), [])

    def _write(self, text):
        path = os.path.join(self.dir, "litellm.yaml")
        with open(path, "w") as handle:
            handle.write(text)
        return path

    def test_messages_lanes_cover_direct_deployments_and_fallback_parents(self):
        path = self._write("""
model_list:
  - {model_name: domestic.heavy, litellm_params: {model: chatgpt/responses/gpt-5.6-sol}}
  - {model_name: international.heavy, litellm_params: {model: zai/glm-5.3}}
  - {model_name: international.heavy-kimi, litellm_params: {model: anthropic/k3}}
  - {model_name: claude-opus, litellm_params: {model: anthropic/claude-opus-5-6}}
  - {model_name: claude-opus-or, litellm_params: {model: openrouter/anthropic/claude-opus-5.6}}
router_settings:
  fallbacks: [{"international.heavy": ["international.heavy-kimi"]}, {"domestic.heavy": []}]
""")
        self.assertEqual(FF.messages_dialect_lanes(path), frozenset({
            "international.heavy", "international.heavy-kimi", "claude-opus"}))

    def test_messages_lanes_fail_open_to_empty(self):
        self.assertEqual(FF.messages_dialect_lanes(""), frozenset())
        self.assertEqual(FF.messages_dialect_lanes(self._write(": : not yaml [")),
                         frozenset())

    def test_build_app_wires_the_messages_lanes(self):
        path = self._write("""
model_list:
  - {model_name: domestic.heavy, litellm_params: {model: anthropic/k3}, model_info: {public: true}}
""")
        with mock.patch.dict(os.environ, {"CONFIG_FILE_PATH": path,
                                          "FERRY_FLEETS": self.state_path}):
            with mock.patch("sys.stderr", io.StringIO()):
                app = FF.build_app(litellm_app=mock.AsyncMock())
        self.assertEqual(app.messages_lanes, frozenset({"domestic.heavy"}))


# Literal capture from the wire: Codex 0.159 multi-agent hands a subagent its
# task as an `agent_message` input item. The payload is PLAINTEXT but rides in
# a part typed `encrypted_content`, which OpenRouter's native Responses API
# silently drops.
CODEX_AGENT_MESSAGE = {
    "type": "agent_message", "id": "amsg_1", "author": "/root",
    "recipient": "/root/pong_reply",
    "content": [
        {"type": "input_text",
         "text": "Message Type: NEW_TASK\nTask name: /root/pong_reply\n"
                 "Sender: /root\nPayload:\n"},
        {"type": "encrypted_content",
         "encrypted_content": "Reply with exactly: PONG-7731"},
    ],
}


class TestAgentMessagePayload(FleetHarness):
    """Codex's plaintext agent_message payload must survive OpenRouter."""

    def test_the_captured_payload_becomes_an_input_text_part(self):
        doc = {"input": [copy.deepcopy(CODEX_AGENT_MESSAGE)]}
        self.assertTrue(FF.rewrite_agent_message_payload(doc))
        parts = doc["input"][0]["content"]
        self.assertEqual(parts[0], CODEX_AGENT_MESSAGE["content"][0])
        self.assertEqual(parts[1], {"type": "input_text",
                                    "text": "Reply with exactly: PONG-7731"})
        for key in ("type", "id", "author", "recipient"):
            self.assertEqual(doc["input"][0][key], CODEX_AGENT_MESSAGE[key])

    def test_the_input_objects_are_copied_not_mutated(self):
        item = copy.deepcopy(CODEX_AGENT_MESSAGE)
        snapshot = copy.deepcopy(item)
        doc = {"input": [item]}
        self.assertTrue(FF.rewrite_agent_message_payload(doc))
        self.assertEqual(item, snapshot)

    def test_reasoning_encrypted_content_is_left_alone(self):
        reasoning = {"type": "reasoning", "id": "rs_1", "summary": [],
                     "encrypted_content": "gAAAAAopaqueblob=="}
        doc = {"input": [reasoning, copy.deepcopy(CODEX_AGENT_MESSAGE)]}
        self.assertTrue(FF.rewrite_agent_message_payload(doc))
        self.assertEqual(doc["input"][0], reasoning)
        only = {"input": [copy.deepcopy(reasoning)]}
        before = json.dumps(only)
        self.assertFalse(FF.rewrite_agent_message_payload(only))
        self.assertEqual(json.dumps(only), before)

    def test_other_items_and_parts_are_untouched(self):
        other_part = {"type": "input_image", "image_url": "data:x"}
        msg = {"type": "message", "role": "user",
               "content": [{"type": "encrypted_content",
                            "encrypted_content": "not an agent_message"}]}
        agent = copy.deepcopy(CODEX_AGENT_MESSAGE)
        agent["content"].append(other_part)
        doc = {"input": ["plain string item", msg, agent]}
        self.assertTrue(FF.rewrite_agent_message_payload(doc))
        self.assertEqual(doc["input"][0], "plain string item")
        self.assertEqual(doc["input"][1], msg)
        self.assertEqual(doc["input"][2]["content"][2], other_part)

    def test_malformed_shapes_fail_open(self):
        shapes = [
            {"input": "just a string"},
            {"input": {"type": "agent_message"}},
            {"input": [{"type": "agent_message", "content": "text"}]},
            {"input": [{"type": "agent_message"}]},
            {"input": [{"type": "agent_message", "content": [
                {"type": "encrypted_content"}]}]},
            {"input": [{"type": "agent_message", "content": [
                {"type": "encrypted_content", "encrypted_content": 7}]}]},
            {"input": [{"type": "agent_message", "content": [None, "x", 3]}]},
            {"input": [None, 1, "x"]},
            {},
        ]
        for doc in shapes:
            with self.subTest(doc=doc):
                before = json.dumps(doc)
                self.assertFalse(FF.rewrite_agent_message_payload(doc))
                self.assertEqual(json.dumps(doc), before)
        self.assertFalse(FF.rewrite_agent_message_payload("not a dict"))
        self.assertFalse(FF.rewrite_agent_message_payload(None))

    def test_a_raising_pass_leaves_the_document_untouched(self):
        class Boom(dict):
            def get(self, *args):
                raise RuntimeError("boom")
        doc = {"input": [Boom(type="agent_message", content=[
            {"type": "encrypted_content", "encrypted_content": "x"}])]}
        self.assertFalse(FF.rewrite_agent_message_payload(doc))

    def test_end_to_end_the_rewritten_bytes_reach_the_app(self):
        app = BodyApp()
        raw = json.dumps({"model": "domestic.heavy",
                          "input": [CODEX_AGENT_MESSAGE]}).encode()
        scope, sent = self.drive_body(
            self.mw(app), "/v1/responses", raw,
            headers=[(b"content-length", str(len(raw)).encode())])
        self.assertEqual(collect(sent)[0]["status"], 200)
        doc = json.loads(app.body)
        self.assertEqual(doc["input"][0]["content"][1],
                         {"type": "input_text",
                          "text": "Reply with exactly: PONG-7731"})
        self.assertNotIn(b"encrypted_content", app.body)
        self.assertNotEqual(app.body, raw)
        headers = dict((bytes(k).lower(), bytes(v)) for k, v in scope["headers"])
        self.assertEqual(headers[b"content-length"], str(len(app.body)).encode())

    def test_a_body_without_agent_messages_is_forwarded_byte_for_byte(self):
        app = BodyApp()
        # Deliberately non-compact JSON: any re-serialization would show.
        raw = (b'{"model": "domestic.heavy",  "input": [{"type": "reasoning",'
               b' "encrypted_content": "gAAAA=="}, "hi"]}')
        self.drive_body(self.mw(app), "/v1/responses", raw,
                        headers=[(b"content-length", str(len(raw)).encode())])
        self.assertEqual(app.body, raw)

    def test_other_paths_are_not_rewritten(self):
        app = BodyApp()
        raw = json.dumps({"model": "domestic.heavy",
                          "input": [CODEX_AGENT_MESSAGE]}).encode()
        self.drive_body(self.mw(app), "/v1/chat/completions", raw)
        self.assertEqual(app.body, raw)

    def test_the_bare_responses_alias_is_rewritten_too(self):
        app = BodyApp()
        raw = json.dumps({"model": "domestic.heavy",
                          "input": [CODEX_AGENT_MESSAGE]}).encode()
        self.drive_body(self.mw(app), "/responses", raw)
        self.assertNotIn(b"encrypted_content", app.body)

    def test_a_raising_helper_replays_the_original_bytes(self):
        app = BodyApp()
        raw = json.dumps({"model": "domestic.heavy",
                          "input": [CODEX_AGENT_MESSAGE]}).encode()
        with mock.patch.object(FF, "rewrite_agent_message_payload",
                               side_effect=RuntimeError("boom")):
            self.drive_body(self.mw(app), "/v1/responses", raw)
        self.assertEqual(app.body, raw)


class TestFleetWarn(unittest.TestCase):
    """One line per distinct failure per interval — a signal, not a flood."""

    def setUp(self):
        FF._FLEET_WARNED.clear()

    def tearDown(self):
        FF._FLEET_WARNED.clear()

    def test_the_first_failure_writes_one_line(self):
        out = io.StringIO()
        self.assertTrue(FF._fleet_warn(ValueError("boom"), stream=out,
                                       clock=lambda: 100.0))
        self.assertEqual(len(out.getvalue().strip().splitlines()), 1)
        self.assertIn("boom", out.getvalue())
        self.assertIn("ValueError", out.getvalue())

    def test_the_line_names_what_the_caller_did(self):
        # A corrupt fleets.json reroutes to the first fleet; anything else
        # fails open. The operator reading stderr must see which one happened.
        out = io.StringIO()
        FF._fleet_warn(ValueError("boom"), stream=out, clock=lambda: 100.0)
        self.assertIn("fleet resolution failed open:", out.getvalue())
        out = io.StringIO()
        FF._fleet_warn(FF.FleetStateError("bad"), stream=out,
                       clock=lambda: 100.0,
                       action="fell back to the first fleet")
        self.assertIn("fleet resolution fell back to the first fleet:",
                      out.getvalue())
        self.assertNotIn("failed open", out.getvalue())

    def test_the_same_failure_inside_the_interval_is_silent(self):
        out = io.StringIO()
        FF._fleet_warn(ValueError("boom"), stream=out, clock=lambda: 100.0)
        out.truncate(0)
        out.seek(0)
        self.assertFalse(FF._fleet_warn(ValueError("boom"), stream=out,
                                        clock=lambda: 100.0 + 59))
        self.assertEqual(out.getvalue(), "")

    def test_the_same_failure_after_the_interval_writes_again(self):
        out = io.StringIO()
        FF._fleet_warn(ValueError("boom"), stream=out, clock=lambda: 100.0)
        out.truncate(0)
        out.seek(0)
        self.assertTrue(FF._fleet_warn(ValueError("boom"), stream=out,
                                       clock=lambda: 100.0 + 61))
        self.assertIn("boom", out.getvalue())

    def test_a_different_failure_writes_immediately(self):
        out = io.StringIO()
        FF._fleet_warn(ValueError("boom"), stream=out, clock=lambda: 100.0)
        out.truncate(0)
        out.seek(0)
        self.assertTrue(FF._fleet_warn(ValueError("other"), stream=out,
                                       clock=lambda: 100.0))
        self.assertIn("other", out.getvalue())


class TestFleetCatalogue(FleetHarness):
    PUBLIC = frozenset({
        "domestic.heavy", "domestic.medium", "domestic.flash", "domestic.super-flash",
        "international.heavy", "international.medium", "international.flash", "international.super-flash",
        "local-orch", "local-sub"})

    def _payload(self, *names):
        # Own builder, not the shared `body()` helper: `body()` emits only
        # `{"id": i, "object": "model"}`, which is byte-identical across
        # fleets, so a fleet-carrying field is needed for the dom/intl and
        # sticky/plain assertions below to mean anything. Mirrors Task 3's
        # `_payload`, with `owned_by` set to the real per-lane model string
        # (from FLEETS) so `domestic.flash` and `international.flash` differ.
        def owner(name):
            if "." in name:
                fleet, lane = name.split(".", 1)
                return FLEETS.get(fleet, {}).get(lane, name)
            return name
        return json.dumps({"object": "list",
                           "data": [{"id": n, "object": "model", "owned_by": owner(n)}
                                    for n in names]}).encode()

    def _list(self, headers=None, client=("127.0.0.1", 5000), state="use"):
        payload = self._payload("domestic.heavy", "domestic.medium", "domestic.flash", "domestic.super-flash",
                       "international.heavy", "international.medium", "international.flash",
                       "international.super-flash", "local-orch", "local-sub",
                       "domestic.flash-luna", "domestic.medium-terra", "international.medium-glm")
        app = RecordingApp(payload)
        mw = self.mw(app, state=state, public=self.PUBLIC)
        scope = {"type": "http", "path": "/v1/models", "method": "GET",
                 "client": client, "headers": list(headers or [])}
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)

        asyncio.run(mw(scope, receive, send))
        return collect(sent)

    def test_medium_metadata_matches_selected_fleet_and_fallback_hops_stay_hidden(self):
        for fleet in FLEETS:
            with self.subTest(fleet=fleet):
                start, payload = self._list(headers=[(b"x-ferry-fleet", fleet.encode())])
                self.assertEqual(start["status"], 200)
                entries = {entry["id"]: entry for entry in json.loads(payload)["data"]}
                source = entries[fleet + ".medium"]
                self.assertEqual(entries["medium"], dict(source, id="medium"))
                self.assertEqual(entries["medium"]["owned_by"], FLEETS[fleet]["medium"])
                self.assertEqual(ids(payload)[:4], ["heavy", "medium", "flash", "super-flash"])
                for explicit in ("domestic.medium", "international.medium"):
                    self.assertIn(explicit, entries)
                for hidden in ("domestic.medium-terra", "international.medium-glm", "medium-terra", "medium-glm"):
                    self.assertNotIn(hidden, entries)

    def test_the_default_fleet_gets_bare_lanes_prepended(self):
        _, payload = self._list()
        listed = ids(payload)
        self.assertEqual(listed[:4], ["heavy", "medium", "flash", "super-flash"])
        self.assertIn("international.flash", listed)
        self.assertNotIn("domestic.flash-luna", listed)   # hops stay hidden

    def test_the_header_fleet_decides_which_lane_the_bare_name_shadows(self):
        # Same request, one header apart: the CONTROL for the test above. The
        # bare names are identical; what differs is which fleet they came from,
        # which the entry's own copied fields carry.
        _, dom = self._list(headers=[(b"x-ferry-fleet", b"domestic")])
        _, intl = self._list(headers=[(b"x-ferry-fleet", b"international")])
        self.assertEqual(ids(dom)[:4], ids(intl)[:4])
        self.assertNotEqual(dom, intl)

    def test_a_sticky_selection_picks_the_fleet(self):
        # The host's sticky selection (a non-host caller is locked to domestic).
        self.write_state({"default": "domestic", "clients": {"host": "international"}})
        _, sticky = self._list()
        self.write_state({"default": "domestic", "clients": {}})
        _, plain = self._list()
        self.assertNotEqual(sticky, plain)
        self.assertEqual(ids(sticky)[:4], ["heavy", "medium", "flash", "super-flash"])

    def test_state_none_still_only_filters(self):
        _, payload = self._list(state=None)
        listed = ids(payload)
        self.assertNotIn("heavy", listed)
        self.assertIn("domestic.heavy", listed)
        self.assertNotIn("domestic.flash-luna", listed)

    def test_an_unknown_header_fleet_falls_back_to_plain_filtering(self):
        # Fail-open: the catalogue is a read, not a routing decision. A bad
        # header gets its 400 on the next inference call, where it matters.
        # And it is SILENT: an unknown name is an expected fallback, not a
        # degradation, so it must not spend the warner's rate-limit budget.
        with unittest.mock.patch.object(FF, "_fleet_warn") as warn:
            _, payload = self._list(headers=[(b"x-ferry-fleet", b"nope")])
        warn.assert_not_called()
        listed = ids(payload)
        self.assertNotIn("heavy", listed)
        self.assertIn("domestic.heavy", listed)

    def test_a_corrupt_state_file_warns_once_and_still_lists_bare_lanes(self):
        # The catalogue path must be symmetric with the inference path: a
        # corrupt fleets.json degrades to the FIRST fleet and says so once. If
        # it fell back to plain filtering instead, the bare names that `ferry
        # opencode`, `ferry status` and host-reset all match would vanish at
        # exactly the moment inference kept serving them.
        with open(self.state_path, "w") as handle:
            handle.write("{ this is not json")
        st = os.stat(self.state_path)
        os.utime(self.state_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
        with unittest.mock.patch.object(FF, "_fleet_warn") as warn:
            _, payload = self._list()
        self.assertEqual(warn.call_count, 1)
        self.assertIsInstance(warn.call_args[0][0], FF.FleetStateError)
        listed = ids(payload)
        self.assertIn("heavy", listed)
        self.assertIn("flash", listed)
        self.assertIn("super-flash", listed)
        # Control: plain filtering (state=None) is what this used to do, and
        # it is a DIFFERENT body — otherwise the assertion above proves nothing.
        _, control = self._list(state=None)
        self.assertNotIn("heavy", ids(control))

    def test_content_length_matches_the_synthesized_body(self):
        start, payload = self._list()
        length = dict((k.lower(), v) for k, v in start["headers"])[b"content-length"]
        self.assertEqual(int(length), len(payload))


class TestFleetControlPlane(FleetHarness):
    def call(self, method, doc=None, headers=None,
             client=("127.0.0.1", 5000), state="use"):
        raw = b"" if doc is None else json.dumps(doc).encode()
        app = RecordingApp(b"{}")
        mw = self.mw(app, state=state)
        scope = {"type": "http", "path": FF.FLEET_PATH, "method": method,
                 "client": client, "headers": list(headers or [])}
        msgs = [{"type": "http.request", "body": raw, "more_body": False}]
        sent = []

        async def receive():
            return msgs.pop(0) if msgs else {
                "type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)

        asyncio.run(mw(scope, receive, send))
        self.assertEqual(app.calls, 0, "litellm must never see the fleet route")
        start, payload = collect(sent)
        return start["status"], json.loads(payload)

    def test_get_returns_the_document(self):
        self.write_state({"default": "domestic", "clients": {"laptop": "international"}})
        status, doc = self.call("GET", headers=[(b"x-ferry-client", b"laptop")])
        self.assertEqual(status, 200)
        self.assertEqual(doc["you"], "laptop")
        # a non-host caller's effective fleet is the lock, whatever the file
        # says; the file's own entry is still reported under `clients`
        self.assertEqual(doc["fleet"], "domestic")
        self.assertEqual(doc["default"], "domestic")
        self.assertEqual(sorted(doc["fleets"]), ["domestic", "international"])
        self.assertEqual(doc["clients"], {"laptop": "international"})

    def test_get_without_a_bearer_is_401_when_a_key_is_configured(self):
        with mock.patch.dict(os.environ, {"LITELLM_MASTER_KEY": "sk-ferry"}):
            status, _ = self.call("GET")
        self.assertEqual(status, 401)

    def test_get_with_the_right_bearer_is_200(self):
        with mock.patch.dict(os.environ, {"LITELLM_MASTER_KEY": "sk-ferry"}):
            status, _ = self.call("GET", headers=[
                (b"authorization", b"Bearer sk-ferry")])
        self.assertEqual(status, 200)

    def test_get_needs_no_bearer_when_no_key_is_configured(self):
        env = dict(os.environ)
        env.pop("LITELLM_MASTER_KEY", None)
        with mock.patch.dict(os.environ, env, clear=True):
            status, _ = self.call("GET")
        self.assertEqual(status, 200)

    def test_post_sets_only_the_callers_own_selection(self):
        # The host (loopback, headerless) may pick international; its entry is
        # keyed by its own identity and nobody else's.
        status, doc = self.call("POST", {"fleet": "international"},
                                client=("127.0.0.1", 5000))
        self.assertEqual(status, 200)
        self.assertEqual(doc["fleet"], "international")
        self.assertEqual(doc["default"], "domestic")
        with open(self.state_path) as handle:
            self.assertEqual(json.load(handle),
                             {"default": "domestic",
                              "clients": {"host": "international"}})
        # A client may pin domestic, under its own name.
        status, doc = self.call("POST", {"fleet": "domestic"},
                                headers=[(b"x-ferry-client", b"laptop")],
                                client=("192.168.1.50", 5000))
        self.assertEqual(status, 200)
        with open(self.state_path) as handle:
            self.assertEqual(json.load(handle)["clients"],
                             {"host": "international", "laptop": "domestic"})

    def test_post_null_clears_the_selection(self):
        self.write_state({"default": "domestic", "clients": {"laptop": "international"}})
        status, doc = self.call("POST", {"fleet": None},
                                headers=[(b"x-ferry-client", b"laptop")])
        self.assertEqual(status, 200)
        self.assertEqual(doc["fleet"], "domestic")
        with open(self.state_path) as handle:
            self.assertEqual(json.load(handle)["clients"], {})

    def test_default_true_from_loopback_sets_the_host_default(self):
        status, doc = self.call("POST", {"fleet": "international", "default": True},
                                client=("127.0.0.1", 5000))
        self.assertEqual(status, 200)
        self.assertEqual(doc["default"], "international")

    def test_default_true_from_the_lan_is_403(self):
        status, doc = self.call("POST", {"fleet": "international", "default": True},
                                client=("192.168.1.50", 5000))
        self.assertEqual(status, 403)
        self.assertEqual(doc["error"]["type"], "ferry_fleet")
        self.assertIn("host's to set", doc["error"]["message"])
        with open(self.state_path) as handle:
            self.assertEqual(json.load(handle)["default"], "domestic")

    def test_post_an_unknown_fleet_is_400_naming_the_fleets(self):
        status, doc = self.call("POST", {"fleet": "nope"})
        self.assertEqual(status, 400)
        self.assertEqual(doc["error"]["type"], "ferry_fleet")
        self.assertIn("unknown fleet 'nope'", doc["error"]["message"])
        self.assertIn("international", doc["error"]["message"])

    def test_post_a_body_without_a_fleet_key_is_400(self):
        status, doc = self.call("POST", {"default": True},
                                client=("127.0.0.1", 5000))
        self.assertEqual(status, 400)
        self.assertEqual(doc["error"]["type"], "ferry_fleet")

    def test_default_true_with_a_null_fleet_is_400(self):
        status, doc = self.call("POST", {"fleet": None, "default": True},
                                client=("127.0.0.1", 5000))
        self.assertEqual(status, 400)
        self.assertEqual(doc["error"]["type"], "ferry_fleet")
        self.assertIn("needs a fleet name, not null", doc["error"]["message"])
        with open(self.state_path) as handle:
            self.assertEqual(json.load(handle)["default"], "domestic")

    def test_a_string_default_is_not_the_default(self):
        # `default` is honoured only as the literal True, so the STRING "true"
        # sets the caller's own selection instead. Pinned so a future
        # bool(doc.get("default")) refactor trips here.
        status, _ = self.call("POST", {"fleet": "international", "default": "true"},
                              client=("127.0.0.1", 5000))
        self.assertEqual(status, 200)
        with open(self.state_path) as handle:
            saved = json.load(handle)
        self.assertEqual(saved["default"], "domestic")
        self.assertEqual(saved["clients"], {"host": "international"})

    def test_post_a_non_json_body_is_400(self):
        app = RecordingApp(b"{}")
        mw = self.mw(app)
        scope = {"type": "http", "path": FF.FLEET_PATH, "method": "POST",
                 "client": ("127.0.0.1", 5000), "headers": []}
        msgs = [{"type": "http.request", "body": b"nope", "more_body": False}]
        sent = []

        async def receive():
            return msgs.pop(0) if msgs else {
                "type": "http.request", "body": b"", "more_body": False}

        async def send(m):
            sent.append(m)

        asyncio.run(mw(scope, receive, send))
        self.assertEqual(collect(sent)[0]["status"], 400)

    def test_put_is_405(self):
        status, _ = self.call("PUT", {"fleet": "domestic"})
        self.assertEqual(status, 405)

    def test_no_fleets_in_the_config_is_503(self):
        status, doc = self.call("GET", state=None)
        self.assertEqual(status, 503)
        self.assertEqual(doc, {"errors": ["no fleets in this config"]})

    def test_the_fleet_route_is_never_tapped_as_inference(self):
        self.assertFalse(FF.is_inference_path(FF.FLEET_PATH))


class TestFleetGapLog(unittest.TestCase):
    """build_app imports litellm and cannot run here, so its one piece of
    logic — the startup gap report — is a module function the suite drives
    directly."""

    def test_a_fleet_missing_a_cloud_lane_is_reported(self):
        import io
        buf = io.StringIO()
        gaps = FF.log_fleet_gaps(
            {"domestic": {"heavy": "a", "medium": "m", "flash": "b", "super-flash": "c"},
             "international": {"heavy": "a"}}, stream=buf)
        self.assertEqual(len(gaps), 3)
        text = buf.getvalue()
        self.assertIn("international", text)
        self.assertIn("flash", text)
        self.assertIn("super-flash", text)
        self.assertNotIn("domestic", text)

    def test_a_complete_lineup_prints_nothing(self):
        import io
        buf = io.StringIO()
        gaps = FF.log_fleet_gaps(
            {"domestic": {"heavy": "a", "medium": "m", "flash": "b", "super-flash": "c"}},
            stream=buf)
        self.assertEqual(gaps, [])
        self.assertEqual(buf.getvalue(), "")

    def test_no_fleets_prints_nothing(self):
        import io
        buf = io.StringIO()
        self.assertEqual(FF.log_fleet_gaps({}, stream=buf), [])
        self.assertEqual(buf.getvalue(), "")

    def test_a_broken_stream_never_raises(self):
        # Startup logging must not be able to take the front door down.
        class Boom:
            def write(self, _):
                raise IOError("no stderr")

        self.assertEqual(
            FF.log_fleet_gaps({"x": {}}, stream=Boom()),
            FF.fleet_gaps({"x": {}}))

    def test_state_is_none_when_there_are_no_fleets(self):
        # The wiring build_app performs, asserted on the same expression.
        fleets = FF.discover_fleets("/nonexistent/litellm.yaml")
        self.assertEqual(fleets, {})
        state = FF.FleetState(FF.fleet_state_path("/tmp/x/litellm.yaml"),
                              fleets) if fleets else None
        self.assertIsNone(state)
        mw = LaneCatalogueFilter(RecordingApp(b""), LANES,
                                 fleets=fleets, state=state)
        self.assertIsNone(mw.state)
        self.assertEqual(mw.fleets, {})


class TestFleetPublicGapLog(unittest.TestCase):
    """Fleets with no public lane is a legitimate config that silently empties
    /v1/models of every bare name. One startup line is the only signal."""

    FLEETS = {"domestic": {"heavy": "a"}, "international": {"heavy": "b"}}

    def test_fleets_with_no_public_lane_write_one_line(self):
        import io
        buf = io.StringIO()
        self.assertTrue(FF.log_fleet_public_gap(self.FLEETS, frozenset(),
                                                stream=buf))
        lines = buf.getvalue().strip().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertIn("domestic", lines[0])
        self.assertIn("international", lines[0])
        self.assertIn("model_info.public: true", lines[0])

    def test_fleets_with_a_public_lane_write_nothing(self):
        import io
        buf = io.StringIO()
        self.assertFalse(FF.log_fleet_public_gap(
            self.FLEETS, frozenset({"domestic.heavy"}), stream=buf))
        self.assertEqual(buf.getvalue(), "")

    def test_no_fleets_writes_nothing(self):
        # Fail-open control: a pre-fleets config is not missing anything.
        import io
        buf = io.StringIO()
        self.assertFalse(FF.log_fleet_public_gap({}, frozenset(), stream=buf))
        self.assertEqual(buf.getvalue(), "")

    def test_a_broken_stream_never_raises(self):
        class Boom:
            def write(self, _):
                raise IOError("no stderr")

        self.assertTrue(FF.log_fleet_public_gap(self.FLEETS, frozenset(),
                                                stream=Boom()))


class TestFleetStartupLoad(unittest.TestCase):
    """Spec §4: an unparsable fleets.json is a STARTUP error with the path in
    the message. build_app imports litellm and cannot run here, so the suite
    drives `_load_state_or_die`, the helper build_app calls."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ferry-fleets-boot-")
        self.path = os.path.join(self.dir, "fleets.json")

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_corrupt_file_raises_with_the_path_in_the_message(self):
        with open(self.path, "w") as handle:
            handle.write("{ this is not json")
        state = FF.FleetState(self.path, FLEETS)
        with self.assertRaises(FF.FleetStateError) as caught:
            FF._load_state_or_die(state)
        self.assertIn(self.path, str(caught.exception.args[0]))

    def test_a_valid_file_does_not_raise(self):
        with open(self.path, "w") as handle:
            json.dump({"default": "international", "clients": {}}, handle)
        state = FF.FleetState(self.path, FLEETS)
        self.assertIs(FF._load_state_or_die(state), state)
        self.assertEqual(state.default(), "international")

    def test_a_missing_file_does_not_raise(self):
        # A MISSING file means "nobody has chosen yet", not corruption.
        state = FF.FleetState(self.path, FLEETS)
        FF._load_state_or_die(state)
        self.assertEqual(state.default(), "domestic")

    def test_no_fleets_means_no_state_and_nothing_to_load(self):
        self.assertIsNone(FF._load_state_or_die(None))


class TestFleetStateWriteCache(unittest.TestCase):
    """White-box: _write must NOT cache its document under a mtime it stat'd
    after its own os.replace — another worker's replace can land in between."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="ferry-fleets-cache-")
        self.path = os.path.join(self.dir, "fleets.json")
        with open(self.path, "w") as handle:
            json.dump({"default": "domestic", "clients": {}}, handle)
        self.state = FF.FleetState(self.path, FLEETS)

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_a_write_drops_the_cache_and_the_next_read_reloads(self):
        self.state.set_selection("laptop", "international")
        self.assertIsNone(self.state._doc)
        self.assertIsNone(self.state._mtime)
        self.assertEqual(self.state.selection_for("laptop"), "international")

    def test_two_reads_with_no_write_keep_the_cache(self):
        # Control: dropping the cache on WRITE must not have disabled caching.
        first = self.state.load()
        self.assertIs(self.state.load(), first)



class TestRequestMetrics(unittest.TestCase):
    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"FERRY_EVENTS": "on", "FERRY_STRIP_HEADERS": "0"})
        self.env.start()
        self.metrics = FF._metrics_module()
        self.records = []
        self.tap = mock.Mock()
        self.tap.record_from_headers = FF._events_module().record_from_headers
        self.tap.offer.side_effect = lambda rec: self.records.append(dict(rec))
        self.tap_patch = mock.patch.object(FF, "_tap", return_value=self.tap)
        self.tap_patch.start()
        self.now = 10.0
        self.clock_patch = mock.patch.object(FF.time, "monotonic", side_effect=lambda: self.now)
        self.clock_patch.start()

    def tearDown(self):
        self.clock_patch.stop()
        self.tap_patch.stop()
        self.env.stop()
        self.assertIsNone(self.metrics.CURRENT_METRICS.get())

    def run_request(self, doc, messages, path="/v1/chat/completions", failure=None,
                    send_failure=False):
        seen = []
        delivered = []
        raw = json.dumps(doc).encode()
        async def receive():
            self.now += 0.1
            return {"type": "http.request", "body": raw}
        async def app(scope, recv, send):
            seen.append(await recv())
            for msg in messages:
                self.now += 0.2
                await send(msg)
            if failure is not None:
                raise failure
        async def send(message):
            self.now += 0.3
            if send_failure and message["type"] == "http.response.body":
                raise RuntimeError("send failed")
            delivered.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                self.assertEqual(self.records, [], "event must follow the final send")
        scope = {"type": "http", "path": path, "headers": [], "client": ("127.0.0.1", 1)}
        asyncio.run(LaneCatalogueFilter(app, LANES)(scope, receive, send))
        return seen, delivered, raw

    @staticmethod
    def start(stream=False):
        return {"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/event-stream" if stream else b"application/json"),
            (b"x-litellm-response-duration-ms", b"42")]}

    def test_nonstream_usage_and_wall_time_include_buffering_and_final_send(self):
        body = json.dumps({"choices": [{"message": {"content": "PRIVATE TEXT"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 7,
                "prompt_tokens_details": {"cached_tokens": 3},
                "completion_tokens_details": {"reasoning_tokens": 2}}}).encode()
        messages = [self.start(), {"type": "http.response.body", "body": body}]
        _, delivered, _ = self.run_request({"stream": False, "messages": ["PRIVATE PROMPT"]}, messages)
        self.assertEqual(delivered, messages)
        rec = self.records[0]
        self.assertAlmostEqual(rec["response_start_ms"], 300)
        self.assertAlmostEqual(rec["first_text_ms"], 800)
        self.assertAlmostEqual(rec["total_duration_ms"], 1100)
        self.assertEqual(rec["duration_ms"], 42)
        self.assertEqual([rec[k] for k in ("input_tokens", "output_tokens", "reasoning_tokens", "cached_input_tokens")], [12, 7, 2, 3])
        self.assertIs(rec["response_complete"], True)
        self.assertIs(rec["stream"], False)
        self.assertNotIn("PRIVATE", json.dumps(rec))
        self.assertEqual(len(self.records), 1)

    def test_stream_usage_observed_and_request_options_preserved(self):
        chunk = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        usage = b'data: {"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":4}}\n\ndata: [DONE]\n\n'
        messages = [self.start(True), {"type": "http.response.body", "body": chunk, "more_body": True},
                    {"type": "http.response.body", "body": usage}]
        doc = {"model": "heavy", "stream": True, "stream_options": {"other": 7, "include_usage": False}}
        seen, delivered, _ = self.run_request(doc, messages)
        self.assertEqual(json.loads(seen[0]["body"]), {**doc, "stream_options": {"other": 7, "include_usage": True}})
        self.assertEqual(delivered, messages)
        self.assertEqual(self.records[0]["output_tokens"], 4)
        self.assertIs(self.records[0]["stream"], True)
        self.assertIsNone(self.records[0]["reasoning_tokens"])

    def test_usage_injection_only_for_openai_chat_streams(self):
        for path, streaming in [("/v1/messages", True), ("/v1/responses", True),
                                ("/v1/chat/completions", False)]:
            with self.subTest(path=path, stream=streaming):
                seen, _, raw = self.run_request({"stream": streaming}, [], path=path)
                self.assertEqual(seen[0]["body"], raw)
        seen, _, _ = self.run_request({"stream": True}, [], path="/chat/completions")
        self.assertIs(json.loads(seen[0]["body"])["stream_options"]["include_usage"], True)

    def test_tap_off_never_constructs_metrics_or_changes_stream_options(self):
        with mock.patch.dict(os.environ, {"FERRY_EVENTS": "off"}), mock.patch.object(FF, "_metrics_module", side_effect=AssertionError("must not load")):
            seen, _, raw = self.run_request({"stream": True}, [])
        self.assertEqual(seen[0]["body"], raw)
        self.assertEqual(self.records, [])

    def test_early_end_keeps_partial_usage_and_marks_incomplete(self):
        messages = [self.start(True), {"type": "http.response.body", "more_body": True,
            "body": b'data: {"usage":{"prompt_tokens":10,"completion_tokens":0}}\n\n'}]
        self.run_request({"stream": True}, messages)
        self.assertEqual(self.records[0]["input_tokens"], 10)
        self.assertIs(self.records[0]["response_complete"], False)

    def test_application_exception_and_cancellation_propagate_with_cleanup(self):
        for error in [RuntimeError("app failed"), asyncio.CancelledError()]:
            with self.subTest(error=type(error).__name__):
                self.records.clear()
                with self.assertRaises(type(error)):
                    self.run_request({}, [self.start()], failure=error)
                self.assertIs(self.records[0]["response_complete"], False)
                self.assertIsNone(self.metrics.CURRENT_METRICS.get())

    def test_send_failure_is_not_swallowed_and_is_incomplete(self):
        with self.assertRaisesRegex(RuntimeError, "send failed"):
            self.run_request({}, [self.start(), {"type": "http.response.body", "body": b"{}"}], send_failure=True)
        self.assertIs(self.records[0]["response_complete"], False)
        self.assertEqual(len(self.records), 1)

    def test_missing_response_start_still_emits_incomplete(self):
        with self.assertRaisesRegex(RuntimeError, "before start"):
            self.run_request({}, [], failure=RuntimeError("before start"))
        self.assertEqual(self.records[0]["status"], 0)
        self.assertIs(self.records[0]["response_complete"], False)

    def test_unavailable_or_failing_writer_still_releases_observer_buffer(self):
        for mode in ("unavailable", "headers", "offer"):
            with self.subTest(mode=mode):
                collector = self.metrics.RequestMetrics(clock=lambda: self.now)
                messages = [self.start(), {"type": "http.response.body", "body": b'{"partial":', "more_body": True}]
                tap = mock.Mock()
                tap.record_from_headers = self.tap.record_from_headers
                if mode == "headers":
                    tap.record_from_headers = mock.Mock(side_effect=RuntimeError("headers failed"))
                if mode == "offer":
                    tap.offer.side_effect = RuntimeError("offer failed")
                with mock.patch.object(FF, "_tap", return_value=None if mode == "unavailable" else tap), mock.patch.object(self.metrics, "RequestMetrics", return_value=collector):
                    with self.assertRaisesRegex(RuntimeError, "original"):
                        self.run_request({}, messages, failure=RuntimeError("original"))
                self.assertTrue(collector._finished)
                self.assertEqual(collector._buffer, bytearray())
                self.assertIsNone(self.metrics.CURRENT_METRICS.get())

    def test_observer_failures_do_not_change_the_response(self):
        broken = mock.Mock()
        for name in ("set_request", "start_response", "feed", "finish"):
            getattr(broken, name).side_effect = RuntimeError("observer failed")
        messages = [self.start(), {"type": "http.response.body", "body": b"{}"}]
        with mock.patch.object(self.metrics, "RequestMetrics", return_value=broken):
            _, delivered, _ = self.run_request({}, messages)
        self.assertEqual(delivered, messages)
        self.assertIs(self.records[0]["response_complete"], True)


class TestChatGptInstructions(unittest.TestCase):
    """The Codex prompt litellm injects ahead of every client system prompt.

    litellm's ChatGPT provider prepends CHATGPT_DEFAULT_INSTRUCTIONS ("You are
    Codex ... running as a coding agent in the Codex CLI ... if you notice
    unexpected changes you didn't make, STOP IMMEDIATELY") to the request's
    instructions, so the client's own prompt arrives SECOND and argues with it.
    On this host that clause makes a lane abandon a task the moment another
    agent touches a file in the repo.

    The override is read per request via `os.getenv(...) or DEFAULT`, so an
    empty string is not an override — every branch below is asserted against
    that trap, because a blank file silently restoring the Codex prompt is the
    failure this whole path exists to prevent.
    """

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.home = self.dir.name

    def tearDown(self):
        # main() writes the REAL environment; never leak it into the rest of
        # the suite (or into anything that later imports litellm).
        os.environ.pop(FF.CHATGPT_INSTRUCTIONS_ENV, None)
        os.environ.pop("CONFIG_FILE_PATH", None)

    def _user_file(self, text):
        path = FF.user_chatgpt_instructions_path(self.home)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def _loose_file(self, name, text):
        path = os.path.join(self.home, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def _resolve(self, env):
        return FF.resolve_chatgpt_instructions(env, self.home)

    # ---- (a) the opt-out -------------------------------------------------
    def test_off_keeps_litellms_own_prompt(self):
        self._user_file("Would have won.\n")
        for spelling in ("off", "OFF", "  Off  "):
            with self.subTest(spelling=spelling):
                text, label = self._resolve({FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: spelling})
                self.assertIsNone(text)
                self.assertEqual(label, "off: litellm's built-in Codex prompt")

    def test_off_outranks_an_operator_env(self):
        text, label = self._resolve({
            FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: "off",
            FF.CHATGPT_INSTRUCTIONS_ENV: "operator text",
        })
        self.assertIsNone(text)
        self.assertEqual(label, "off: litellm's built-in Codex prompt")

    # ---- (b) the operator's own export wins outright ---------------------
    def test_an_operator_env_is_never_overwritten(self):
        self._user_file("ferry would have used this.\n")
        text, label = self._resolve({FF.CHATGPT_INSTRUCTIONS_ENV: "operator text"})
        self.assertIsNone(text)
        self.assertEqual(label, "operator env CHATGPT_DEFAULT_INSTRUCTIONS")

    def test_a_blank_operator_env_is_not_an_override(self):
        # litellm's `os.getenv(...) or DEFAULT` treats "" as unset, so a blank
        # value must NOT be mistaken for the operator having decided anything.
        self._user_file("From the user file.\n")
        text, label = self._resolve({FF.CHATGPT_INSTRUCTIONS_ENV: "   \n"})
        self.assertEqual(text, "From the user file.")
        self.assertTrue(label.startswith("file "), label)

    # ---- (c) an explicit path --------------------------------------------
    def test_an_explicit_path_beats_the_user_file(self):
        self._user_file("user file\n")
        path = self._loose_file("explicit.txt", "Explicit prompt.\n")
        text, label = self._resolve({FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: path})
        self.assertEqual(text, "Explicit prompt.")
        self.assertEqual(label, "file %s" % path)

    def test_an_explicit_path_expands_a_tilde(self):
        path = self._loose_file("tilde.txt", "Tilde prompt.\n")
        with mock.patch.dict(os.environ, {"HOME": self.home}):
            text, label = self._resolve(
                {FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: "~/tilde.txt"})
        self.assertEqual(text, "Tilde prompt.")
        self.assertEqual(label, "file %s" % path)

    def test_a_missing_explicit_path_warns_and_falls_back(self):
        self._user_file("Fallback prompt.\n")
        missing = os.path.join(self.home, "gone.txt")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            text, label = self._resolve({FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: missing})
        self.assertEqual(text, "Fallback prompt.")
        self.assertEqual(label, "file %s" % FF.user_chatgpt_instructions_path(self.home))
        self.assertIn(missing, err.getvalue())          # the warning names the path
        self.assertEqual(err.getvalue().count("\n"), 1)  # one line, not a traceback

    def test_a_blank_explicit_path_falls_back_rather_than_blanking(self):
        self._user_file("Fallback prompt.\n")
        blank = self._loose_file("blank.txt", "  \n\n\t\n")
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            text, label = self._resolve({FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: blank})
        self.assertEqual(text, "Fallback prompt.")
        self.assertIn(blank, err.getvalue())

    # ---- (d) the user file ------------------------------------------------
    def test_the_user_file_beats_the_shipped_default(self):
        path = self._user_file("Mine, not ferry's.\n")
        text, label = self._resolve({})
        self.assertEqual(text, "Mine, not ferry's.")
        self.assertEqual(label, "file %s" % path)

    def test_the_user_path_is_under_config_ferry(self):
        self.assertEqual(
            FF.user_chatgpt_instructions_path(self.home),
            os.path.join(self.home, ".config", "ferry", "chatgpt-instructions.txt"))
        self.assertTrue(
            FF.user_chatgpt_instructions_path().startswith(os.path.expanduser("~")))

    def test_a_blank_user_file_falls_through_to_the_shipped_default(self):
        self._user_file("\n   \n")
        text, label = self._resolve({})
        self.assertEqual(label, "ferry default (front/chatgpt-instructions.txt)")
        self.assertIn("You are not running in the Codex CLI", text)

    # ---- (e) the shipped default -----------------------------------------
    def test_the_shipped_default_is_the_last_resort(self):
        text, label = self._resolve({})
        self.assertEqual(label, "ferry default (front/chatgpt-instructions.txt)")
        self.assertTrue(text)

    def test_the_shipped_path_is_module_relative_not_cwd_relative(self):
        # ferry launches the front from wherever the operator's shell happens
        # to be (and uvicorn workers inherit that cwd), so a relative
        # "front/chatgpt-instructions.txt" would resolve to nothing and the
        # Codex prompt would come straight back. The whole-suite run from the
        # repo root cannot see that: only an absolute, module-anchored path can.
        self.assertTrue(os.path.isabs(FF.SHIPPED_CHATGPT_INSTRUCTIONS),
                        FF.SHIPPED_CHATGPT_INSTRUCTIONS)
        self.assertEqual(
            FF.SHIPPED_CHATGPT_INSTRUCTIONS,
            os.path.join(os.path.dirname(os.path.abspath(FF.__file__)),
                         "chatgpt-instructions.txt"))

    def test_the_shipped_default_resolves_from_any_cwd(self):
        # The behavioural half of the assertion above: chdir somewhere with no
        # front/ directory and the last resort must still be readable.
        cwd = os.getcwd()
        os.chdir(self.home)
        try:
            text, label = self._resolve({})
        finally:
            os.chdir(cwd)
        self.assertEqual(label, "ferry default (front/chatgpt-instructions.txt)")
        self.assertIn("You are not running in the Codex CLI", text)

    def test_the_shipped_file_denies_the_codex_cli_runtime(self):
        with open(FF.SHIPPED_CHATGPT_INSTRUCTIONS, "rb") as fh:
            raw = fh.read()
        self.assertTrue(raw.strip(), "the shipped prompt must not be blank")
        raw.decode("ascii")                       # ASCII: it rides an env var
        self.assertTrue(raw.endswith(b"\n"))
        self.assertFalse(raw.endswith(b"\n\n"))   # exactly one trailing newline
        text = raw.decode("ascii")
        # The claim under test is about the model's RUNTIME, not the substring:
        # it must say ferry, and must contradict rather than echo litellm's
        # "you are running as a coding agent in the Codex CLI".
        self.assertIn("You are not running in the Codex CLI", text)
        self.assertIn("llm-ferry", text)
        self.assertNotIn("You are Codex", text)
        self.assertNotIn("running as a coding agent in the Codex CLI", text)

    # ---- (f) nothing readable at all --------------------------------------
    def test_nothing_readable_leaves_litellms_prompt_and_warns(self):
        missing = os.path.join(self.home, "not-shipped.txt")
        err = io.StringIO()
        with mock.patch.object(FF, "SHIPPED_CHATGPT_INSTRUCTIONS", missing):
            with mock.patch("sys.stderr", err):
                text, label = self._resolve({})
        self.assertIsNone(text)
        self.assertEqual(label, "unavailable: litellm's built-in Codex prompt")
        self.assertIn(missing, err.getvalue())

    # ---- reading rules ----------------------------------------------------
    def test_trailing_whitespace_goes_but_the_text_never_empties(self):
        path = self._loose_file("padded.txt", "Line one.\nLine two.  \n\n\n")
        text, _ = self._resolve({FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: path})
        self.assertEqual(text, "Line one.\nLine two.")

    def test_undecodable_bytes_do_not_raise(self):
        path = os.path.join(self.home, "latin.txt")
        with open(path, "wb") as fh:
            fh.write(b"Caf\xe9 prompt.\n")
        text, _ = self._resolve({FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: path})
        self.assertTrue(text.startswith("Caf"))

    def test_a_directory_in_place_of_the_file_is_survivable(self):
        with mock.patch("sys.stderr", io.StringIO()):
            text, label = self._resolve({FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: self.home})
        self.assertEqual(label, "ferry default (front/chatgpt-instructions.txt)")
        self.assertTrue(text)

    # ---- apply ------------------------------------------------------------
    def test_apply_exports_the_resolved_text(self):
        self._user_file("Applied prompt.\n")
        env = {}
        label = FF.apply_chatgpt_instructions(env, self.home)
        self.assertEqual(env[FF.CHATGPT_INSTRUCTIONS_ENV], "Applied prompt.")
        self.assertEqual(label, "file %s" % FF.user_chatgpt_instructions_path(self.home))

    def test_apply_sets_nothing_when_there_is_no_text(self):
        env = {FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: "off"}
        label = FF.apply_chatgpt_instructions(env, self.home)
        self.assertNotIn(FF.CHATGPT_INSTRUCTIONS_ENV, env)
        self.assertEqual(label, "off: litellm's built-in Codex prompt")

    def test_apply_is_idempotent(self):
        # build_app() calls this again inside every uvicorn worker, on an
        # environment main() already exported into. The second pass must not
        # double-write, blank, or otherwise disturb the value.
        self._user_file("Applied prompt.\n")
        env = {}
        FF.apply_chatgpt_instructions(env, self.home)
        second = FF.apply_chatgpt_instructions(env, self.home)
        self.assertEqual(env, {FF.CHATGPT_INSTRUCTIONS_ENV: "Applied prompt."})
        self.assertEqual(second, "operator env CHATGPT_DEFAULT_INSTRUCTIONS")

    # ---- build_app() ------------------------------------------------------
    def test_build_app_applies_before_it_imports_litellm(self):
        # uvicorn's `--factory` launch enters build_app in EVERY worker; a
        # factory-only start (or a worker respawn) never runs main(). Blocking
        # the litellm import proves the export already happened by then, with
        # no litellm installed and no proxy app ever constructed.
        calls = []
        blocked = {"litellm": None, "litellm.proxy": None,
                   "litellm.proxy.proxy_server": None}
        with mock.patch.object(FF, "apply_chatgpt_instructions",
                               side_effect=lambda *a, **k: calls.append(a) or "test"):
            with mock.patch.dict(sys.modules, blocked):
                with self.assertRaises(ImportError):
                    FF.build_app()
        self.assertEqual(len(calls), 1, "build_app must apply the override once")

    # ---- main() -----------------------------------------------------------
    def test_main_exports_and_logs_before_uvicorn_runs(self):
        import types
        seen = {}
        fake = types.ModuleType("uvicorn")
        # Reading the env from inside run() proves the export happened BEFORE
        # uvicorn (and so before it spawns workers, which snapshot os.environ).
        fake.run = lambda *a, **kw: seen.update(
            env=os.environ.get(FF.CHATGPT_INSTRUCTIONS_ENV))
        out = io.StringIO()
        # main() takes the production path (home=None -> expanduser("~")), so
        # HOME must point at the tempdir: an operator who used this feature's
        # OWN documented override (~/.config/ferry/chatgpt-instructions.txt)
        # would otherwise turn the shipped suite red on their machine.
        with mock.patch.dict(os.environ, {"HOME": self.home}, clear=False):
            os.environ.pop(FF.FERRY_CHATGPT_INSTRUCTIONS_ENV, None)
            os.environ.pop(FF.CHATGPT_INSTRUCTIONS_ENV, None)
            sys.modules["uvicorn"] = fake
            try:
                with mock.patch("sys.stdout", out):
                    rc = FF.main(["--config", "x.yaml", "--port", "8090"])
            finally:
                sys.modules.pop("uvicorn", None)
        self.assertEqual(rc, 0)
        self.assertIn("[front] chatgpt instructions: ", out.getvalue())
        self.assertIn("You are not running in the Codex CLI", seen["env"])

    def test_main_prefers_the_operators_own_user_file(self):
        # The other half of the HOME redirect above: with a file in the fake
        # ~/.config/ferry, main() must export THAT and say so — proving the
        # redirect actually reaches the resolver rather than being inert.
        import types
        seen = {}
        fake = types.ModuleType("uvicorn")
        fake.run = lambda *a, **kw: seen.update(
            env=os.environ.get(FF.CHATGPT_INSTRUCTIONS_ENV))
        path = self._user_file("Operator's own preamble.\n")
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"HOME": self.home}, clear=False):
            os.environ.pop(FF.FERRY_CHATGPT_INSTRUCTIONS_ENV, None)
            os.environ.pop(FF.CHATGPT_INSTRUCTIONS_ENV, None)
            sys.modules["uvicorn"] = fake
            try:
                with mock.patch("sys.stdout", out):
                    rc = FF.main(["--config", "x.yaml", "--port", "8090"])
            finally:
                sys.modules.pop("uvicorn", None)
        self.assertEqual(rc, 0)
        self.assertIn("[front] chatgpt instructions: file %s" % path,
                      out.getvalue())
        self.assertEqual(seen["env"], "Operator's own preamble.")

    def test_main_reports_the_opt_out_without_exporting(self):
        import types
        seen = {}
        fake = types.ModuleType("uvicorn")
        fake.run = lambda *a, **kw: seen.update(
            env=os.environ.get(FF.CHATGPT_INSTRUCTIONS_ENV, "<unset>"))
        out = io.StringIO()
        with mock.patch.dict(os.environ, {FF.FERRY_CHATGPT_INSTRUCTIONS_ENV: "off"}):
            os.environ.pop(FF.CHATGPT_INSTRUCTIONS_ENV, None)
            sys.modules["uvicorn"] = fake
            try:
                with mock.patch("sys.stdout", out):
                    rc = FF.main(["--config", "x.yaml", "--port", "8090"])
            finally:
                sys.modules.pop("uvicorn", None)
        self.assertEqual(rc, 0)
        self.assertIn(
            "[front] chatgpt instructions: off: litellm's built-in Codex prompt",
            out.getvalue())
        self.assertEqual(seen["env"], "<unset>")


class TestBuildApp(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.config = os.path.join(self.dir.name, "litellm.yaml")
        with open(self.config, "w") as f:
            f.write("""
model_list:
  - model_name: f1.orch
    litellm_params:
      model: openrouter/google/gemini-2.5-flash
    model_info:
      public: true
""")

    def test_build_app_with_injected_app(self):
        mock_app = mock.AsyncMock()
        with mock.patch.dict(os.environ, {"CONFIG_FILE_PATH": self.config, "FERRY_EVENTS": "1"}):
            app = FF.build_app(litellm_app=mock_app)
            self.assertIsInstance(app, FF.LaneCatalogueFilter)
            self.assertIs(app.app, mock_app)
            self.assertIn("f1.orch", app.public)

    def test_build_app_no_wrap(self):
        mock_app = mock.AsyncMock()
        with mock.patch.dict(os.environ, {"CONFIG_FILE_PATH": self.config}):
            with mock.patch("ferry_front.should_wrap", return_value=False):
                app = FF.build_app(litellm_app=mock_app)
                self.assertIs(app, mock_app)

    def test_build_app_empty_public_logs_gap(self):
        mock_app = mock.AsyncMock()
        cfg = os.path.join(self.dir.name, "empty.yaml")
        with open(cfg, "w") as f:
            f.write("""
model_list:
  - model_name: f1.orch
    litellm_params:
      model: openrouter/google/gemini-2.5-flash
""")
        with mock.patch.dict(os.environ, {"CONFIG_FILE_PATH": cfg}):
            app = FF.build_app(litellm_app=mock_app)
            self.assertIsInstance(app, FF.LaneCatalogueFilter)


class TestSystemCompatHook(unittest.TestCase):
    def test_transform_responses_api_request(self):
        class MockConfig:
            def transform_responses_api_request(self, *args, **kwargs):
                return {"input": [
                    {"role": "system", "type": "message", "content": "system 1"},
                    {"role": "user", "content": "user 1"},
                    {"role": "system", "type": "function", "content": "not message"}
                ]}

        FF.install_chatgpt_system_compat(config_class=MockConfig)
        inst = MockConfig()
        res = inst.transform_responses_api_request()
        roles = [item["role"] for item in res["input"]]
        self.assertEqual(roles, ["developer", "user", "system"])

        # Idempotence (line 1758)
        FF.install_chatgpt_system_compat(config_class=MockConfig)
        self.assertTrue(getattr(MockConfig.transform_responses_api_request, "_ferry_system_compat", False))

    def test_install_chatgpt_system_compat_default_config_class(self):
        import types
        class MockConfig:
            def transform_responses_api_request(self, *args, **kwargs):
                return {"input": []}

        fake_mod = types.SimpleNamespace(ChatGPTResponsesAPIConfig=MockConfig)
        with mock.patch.dict(sys.modules, {
            "litellm.llms.chatgpt.responses.transformation": fake_mod
        }):
            FF.install_chatgpt_system_compat(config_class=None)
            self.assertTrue(getattr(MockConfig.transform_responses_api_request, "_ferry_system_compat", False))


class TestZaiToolSearchStrip(unittest.TestCase):
    """z.ai answers 400 "tools[N].type:type is illegal" to tool_search tools."""

    TOOLS = [
        {"type": "function", "name": "a"},
        {"type": "namespace", "name": "ns"},
        {"type": "tool_search"},
        {"type": "web_search"},
        {"type": "tool_search", "execution": "client"},
    ]

    def _strip(self, model, tools, **extra):
        kwargs = dict(extra, model=model, tools=tools)
        return FF.strip_tool_search_for_zai(kwargs)

    def test_zai_model_drops_tool_search_and_keeps_rest(self):
        original = copy.deepcopy(self.TOOLS)
        tools = copy.deepcopy(self.TOOLS)
        out = self._strip("zai/glm-5.3-flash", tools, input="hi")
        self.assertEqual([t["type"] for t in out["tools"]],
                         ["function", "namespace", "web_search"])
        self.assertEqual(out["input"], "hi")
        # the caller's list and dict are untouched (a retry may need tool_search)
        self.assertEqual(tools, original)
        self.assertIs(out["tools"] is tools, False)

    def test_custom_llm_provider_zai(self):
        out = FF.strip_tool_search_for_zai(
            {"model": "glm-5.3", "custom_llm_provider": "zai",
             "tools": copy.deepcopy(self.TOOLS)})
        self.assertEqual(len(out["tools"]), 3)

    def test_anthropic_adapter_drops_tool_search(self):
        # Kimi K3 (`anthropic/k3`, domestic.heavy): litellm's anthropic adapter
        # raises "Unsupported tool type: tool_search" before any network call.
        out = self._strip("anthropic/k3", copy.deepcopy(self.TOOLS))
        self.assertEqual([t["type"] for t in out["tools"]],
                         ["function", "namespace", "web_search"])
        out = FF.strip_tool_search_for_zai(
            {"model": "k3", "custom_llm_provider": "anthropic",
             "tools": copy.deepcopy(self.TOOLS)})
        self.assertEqual(len(out["tools"]), 3)

    def test_non_zai_untouched(self):
        for model in ("openrouter/z-ai/glm-5.3", "chatgpt/responses/gpt-5.6-luna",
                      "openrouter/anthropic/x", "glm-5.3"):
            self.assertIsNone(self._strip(model, copy.deepcopy(self.TOOLS)), model)

    def test_no_or_malformed_tools_untouched(self):
        self.assertIsNone(FF.strip_tool_search_for_zai({"model": "zai/glm-5.3"}))
        for bad in (None, "x", 5, {"type": "tool_search"}, [], [1, None, "tool_search"],
                    [{"type": "function"}]):
            self.assertIsNone(self._strip("zai/glm-5.3", bad), repr(bad))
        for bad in (None, "x", [], 7):
            self.assertIsNone(FF.strip_tool_search_for_zai(bad))
        self.assertIsNone(FF.strip_tool_search_for_zai({"model": 5, "tools": []}))

    def test_malformed_entries_are_kept(self):
        out = self._strip("zai/glm-5.3", ["x", None, {"type": "tool_search"}])
        self.assertEqual(out["tools"], ["x", None])

    def test_install_registers_hook_idempotently(self):
        class Base:
            pass
        callbacks = []
        self.assertTrue(FF.install_zai_tool_compat(callbacks=callbacks, logger_base=Base))
        self.assertTrue(FF.install_zai_tool_compat(callbacks=callbacks, logger_base=Base))
        self.assertEqual(len(callbacks), 1)
        hook = callbacks[0]
        self.assertIsInstance(hook, Base)
        kwargs = {"model": "zai/glm-5.3", "tools": copy.deepcopy(self.TOOLS)}
        out = asyncio.run(hook.async_pre_call_deployment_hook(kwargs, None))
        self.assertEqual(len(out["tools"]), 3)
        other = {"model": "openrouter/x", "tools": copy.deepcopy(self.TOOLS)}
        self.assertIsNone(asyncio.run(hook.async_pre_call_deployment_hook(other, None)))

    def test_install_fails_open(self):
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertFalse(FF.install_zai_tool_compat(callbacks=object(), logger_base=object))


class TestReasoningUsageHook(unittest.TestCase):
    def test_install_reasoning_usage_hook_default_adapter(self):
        import types
        class MockAdapter:
            @classmethod
            def _translate_openai_usage_to_anthropic_usage_delta(cls, usage):
                return usage

        fake_mod = types.SimpleNamespace(LiteLLMAnthropicMessagesAdapter=MockAdapter)
        with mock.patch.dict(sys.modules, {
            "litellm.llms.anthropic.experimental_pass_through.adapters.transformation": fake_mod
        }):
            ok = FF.install_reasoning_usage_hook(adapter=None)
            self.assertTrue(ok)

    def test_install_and_translate_reasoning(self):
        class MockAdapter:
            @classmethod
            def _translate_openai_usage_to_anthropic_usage_delta(cls, usage):
                return {"original": usage}

        collector = mock.Mock()
        metrics = FF._metrics_module()
        token = metrics.CURRENT_METRICS.set(collector)
        try:
            ok = FF.install_reasoning_usage_hook(adapter=MockAdapter)
            self.assertTrue(ok)

            # Second call is idempotent
            self.assertTrue(FF.install_reasoning_usage_hook(adapter=MockAdapter))

            # Call translate with reasoning tokens
            usage = {"completion_tokens_details": {"reasoning_tokens": 100}}
            res = MockAdapter._translate_openai_usage_to_anthropic_usage_delta(usage)
            self.assertEqual(res, {"original": usage})
            collector.observe_openai_usage.assert_called_once_with(usage)

            # Call translate with invalid / non-numeric reasoning tokens
            collector.reset_mock()
            MockAdapter._translate_openai_usage_to_anthropic_usage_delta({"completion_tokens_details": {"reasoning_tokens": True}})
            collector.observe_openai_usage.assert_not_called()

            # Call translate when collector raises (lines 587-588)
            collector.observe_openai_usage.side_effect = RuntimeError("collector fail")
            MockAdapter._translate_openai_usage_to_anthropic_usage_delta({"completion_tokens_details": {"reasoning_tokens": 50}})
        finally:
            metrics.CURRENT_METRICS.reset(token)

    def test_install_failure_returns_false(self):
        class BadAdapter:
            pass

        with mock.patch("sys.stderr", io.StringIO()):
            ok = FF.install_reasoning_usage_hook(adapter=BadAdapter)
            self.assertFalse(ok)


class TestEdgeCasesAndBranches(unittest.TestCase):
    def test_live_router(self):
        import types
        mock_ps = types.SimpleNamespace(llm_router="live_router")
        fake_proxy = types.SimpleNamespace(proxy_server=mock_ps)
        fake_litellm = types.SimpleNamespace(proxy=fake_proxy)
        with mock.patch.dict(sys.modules, {
            "litellm": fake_litellm,
            "litellm.proxy": fake_proxy,
            "litellm.proxy.proxy_server": mock_ps,
        }):
            self.assertEqual(FF._live_router(), "live_router")
        with mock.patch.dict(sys.modules, {"litellm.proxy.proxy_server": None}):
            self.assertIsNone(FF._live_router())

    def test_parse_reorder_body_validation_edges(self):
        # line 202: doc not a dict
        c, err = FF.parse_reorder_body(b"[]")
        self.assertEqual(err, "body must be a JSON object")

        # line 207: order seq not a list
        c, err = FF.parse_reorder_body(b'{"order": {"l1": "bad"}}')
        self.assertEqual(err, "order['l1'] must be a list")

        # line 209: order seq empty
        c, err = FF.parse_reorder_body(b'{"order": {"l1": []}}')
        self.assertEqual(err, "order['l1'] may not be empty")

        # line 220: chains seq not a list
        c, err = FF.parse_reorder_body(b'{"chains": {"l1": "bad"}}')
        self.assertEqual(err, "chains['l1'] must be a list of model names")

        # line 222: chains seq item not a str
        c, err = FF.parse_reorder_body(b'{"chains": {"l1": [123]}}')
        self.assertEqual(err, "chains['l1'] must be a list of model names")

    def test_apply_reorder_fallbacks(self):
        import types
        # router where get_model_groups raises, and model_list has entries
        router = types.SimpleNamespace(
            model_group_alias={},
            get_model_groups=mock.Mock(side_effect=RuntimeError("no groups")),
            model_list=[{"model_name": "orch"}, {"model_name": "flash"}],
            fallbacks=[],
        )
        ok, errs = FF.service_reorder(router, {"orch": ["flash"]})
        self.assertTrue(ok)
        self.assertEqual(errs, [])

        # router where get_model_groups raises and model_list access/iter raises
        class BadRouter:
            model_group_alias = {}
            def get_model_groups(self):
                raise RuntimeError("err")
            @property
            def model_list(self):
                raise RuntimeError("bad list")
            fallbacks = []

        ok, errs = FF.service_reorder(BadRouter(), {"orch": ["flash"]})
        self.assertFalse(ok)
        self.assertIn("lane 'orch' is not served by the running proxy", errs)

    def test_deployment_dict_exceptions(self):
        router = mock.Mock()
        router.get_deployment_by_model_group_name.side_effect = RuntimeError("fail")
        self.assertIsNone(FF._deployment_dict(router, "orch"))

        router.get_deployment_by_model_group_name.side_effect = None
        dep = mock.Mock()
        dep.to_json.side_effect = RuntimeError("json fail")
        router.get_deployment_by_model_group_name.return_value = dep
        self.assertIsNone(FF._deployment_dict(router, "orch"))

    def test_parse_promote_body_edges(self):
        self.assertEqual(FF.parse_promote_body(b"not json")[3], "body is not JSON")
        self.assertEqual(FF.parse_promote_body(b"[]")[3], "body must be a JSON object")

    def test_live_ids_exception(self):
        class BadRouter:
            @property
            def model_list(self):
                raise RuntimeError("fail")
        self.assertEqual(FF._live_ids(BadRouter()), set())

    def test_validate_promote_same_id(self):
        import types
        dep = {"model_info": {"id": "same_id"}, "litellm_params": {}}
        router = types.SimpleNamespace(
            get_deployment_by_model_group_name=lambda name: dep,
            fallbacks=[{"lane1": ["hop1"]}],
            model_list=[],
        )
        errs = FF.validate_promote(router, "lane1", "hop1")
        self.assertIn("lane 'lane1' and hop 'hop1' share one deployment — nothing to swap", errs)

    def test_service_promote_edges(self):
        import types
        dep_no_id1 = {"model_info": {"id": "lane_id"}, "litellm_params": {}}
        dep_no_id2 = {"model_info": {"id": ""}, "litellm_params": {}}
        router = types.SimpleNamespace(
            get_deployment_by_model_group_name=lambda name: dep_no_id1 if name == "lane" else dep_no_id2,
            fallbacks=[{"lane": ["hop"]}],
            model_list=[],
        )
        ok, errs, ids = FF.service_promote(router, "lane", "hop")
        self.assertFalse(ok)
        self.assertEqual(errs, ["both deployments need a model_info.id to evict"])

        dep1 = {"model_info": {"id": "id1"}, "litellm_params": {}}
        dep2 = {"model_info": {"id": "id2"}, "litellm_params": {}}
        router2 = types.SimpleNamespace(
            get_deployment_by_model_group_name=lambda name: dep1 if name == "lane" else dep2,
            fallbacks=[{"lane": ["hop"]}],
            model_list=[],
        )
        ok, errs, ids = FF.service_promote(router2, "lane", "hop", ids={"lane_id": "same", "hop_id": "same"})
        self.assertFalse(ok)
        self.assertEqual(errs, ["lane_id and hop_id must differ"])

        class MockDeployment:
            def __init__(self, model_name, litellm_params, model_info):
                self.model_name = model_name
                self.litellm_params = litellm_params
                self.model_info = model_info

        fake_router_module = types.SimpleNamespace(Deployment=MockDeployment)
        router_good = types.SimpleNamespace(
            get_deployment_by_model_group_name=lambda name: dep1 if name == "lane" else dep2,
            fallbacks=[{"lane": ["hop"]}],
            model_list=[],
            upsert_deployment=mock.Mock(),
            delete_deployment=mock.Mock(),
        )
        with mock.patch.dict(sys.modules, {"litellm.types.router": fake_router_module}):
            ok, errs, ids = FF.service_promote(router_good, "lane", "hop")
            self.assertTrue(ok)
            self.assertEqual(router_good.upsert_deployment.call_count, 2)

        router_fail = types.SimpleNamespace(
            get_deployment_by_model_group_name=lambda name: dep1 if name == "lane" else dep2,
            fallbacks=[{"lane": ["hop"]}],
            model_list=[],
            upsert_deployment=mock.Mock(side_effect=RuntimeError("upsert broke")),
            delete_deployment=mock.Mock(),
        )
        ok, errs, ids = FF.service_promote(router_fail, "lane", "hop")
        self.assertFalse(ok)
        self.assertIn("primary swap failed: RuntimeError: upsert broke", errs[0])

    def test_metrics_module_exec_failure(self):
        sys.modules.pop("ferry_metrics", None)
        with mock.patch("importlib.util.spec_from_file_location") as m_spec:
            spec = mock.Mock()
            spec.loader.exec_module.side_effect = RuntimeError("loader failed")
            m_spec.return_value = spec
            with self.assertRaises(RuntimeError):
                FF._metrics_module()

    def test_reset_tap_close_error(self):
        tap_mock = mock.Mock()
        tap_mock.close.side_effect = RuntimeError("cannot close")
        FF._TAP = tap_mock
        FF.reset_tap()
        self.assertIsNone(FF._TAP)

    def test_tap_and_comply_events_module_error(self):
        FF._TAP = None
        FF._COMPLY = None
        with mock.patch("ferry_front._events_module", side_effect=RuntimeError("no events")):
            self.assertIsNone(FF._tap())
            self.assertIsNone(FF._comply_fn())

    def test_public_lane_names_and_discover_fleets_edges(self):
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as f:
            f.write("""
model_list:
  - "not-a-dict"
  - model_name: ".emptyfleet"
    litellm_params: {model: "x"}
  - model_name: "emptylane."
    litellm_params: {model: "y"}
  - model_name: "valid.flash"
    model_info: {public: true}
    litellm_params: {model: "z"}
""")
            path = f.name
        try:
            pub = FF._public_lane_names(path)
            self.assertEqual(pub, frozenset({"valid.flash"}))
            fleets = FF.discover_fleets(path)
            self.assertIn("valid", fleets)
            self.assertNotIn("", fleets)
        finally:
            os.unlink(path)

    def test_fleet_state_oserror_and_write_failure(self):
        fs = FF.FleetState("/tmp/nonexistent-fleet-state.json", {})
        with mock.patch("os.stat", side_effect=PermissionError("denied")):
            with self.assertRaises(FF.FleetStateError):
                fs.load()

        with tempfile.TemporaryDirectory() as td:
            state_file = os.path.join(td, "fleets.json")
            fs = FF.FleetState(state_file, {})
            with mock.patch("os.replace", side_effect=OSError("disk error")):
                with self.assertRaises(OSError):
                    fs._write({"clients": {}})
            with mock.patch("os.replace", side_effect=OSError("disk error")):
                with mock.patch("os.unlink", side_effect=OSError("unlink error")):
                    with self.assertRaises(OSError):
                        fs._write({"clients": {}})

    def test_header_text_decode_error(self):
        class BadBytes(bytes):
            def decode(self, *args, **kwargs):
                raise UnicodeError("cannot decode")
        self.assertEqual(FF._header_text({b"h": BadBytes(b"val")}, b"h"), "")

    def test_fleet_warn_exception(self):
        FF._FLEET_WARNED.clear()
        stream = mock.Mock()
        stream.write.side_effect = RuntimeError("stream broke")
        self.assertFalse(FF._fleet_warn(RuntimeError("test"), stream=stream))

    def test_header_map_exception(self):
        class BadHeaders:
            def __iter__(self):
                raise RuntimeError("err")
        self.assertEqual(FF._header_map({"headers": BadHeaders()}), {})

    def test_set_content_length_exception(self):
        class BadScope(dict):
            def __setitem__(self, key, value):
                raise RuntimeError("readonly")
        scope = BadScope({"headers": []})
        FF._set_content_length(scope, 10)

    def test_warn_chatgpt_instructions_exception(self):
        with mock.patch("sys.stderr.write", side_effect=RuntimeError("stderr fail")):
            FF._warn_chatgpt_instructions("warning message")


class TestControlPlaneAndInferenceCoverage(FleetHarness):
    def setUp(self):
        super().setUp()
        # Some tests here arm FERRY_EVENTS=1 and drive requests from
        # 192.168.1.100. Without a path the tap appends to the live
        # $TMPDIR/ferry-logs/ferry-events.ndjson, so aim it at a temp file.
        ev_dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, ev_dir, True)
        FF.reset_tap(os.path.join(ev_dir, "ferry-events.ndjson"))
        self.addCleanup(FF.reset_tap, None)

    def drive_request(self, mw, path, method="POST", raw=b"", headers=None, client=("127.0.0.1", 5000)):
        scope = {"type": "http", "path": path, "method": method,
                 "client": client,
                 "headers": list(headers or [])}
        msgs = [{"type": "http.request", "body": raw, "more_body": False}]
        sent = []

        async def receive():
            if not msgs:
                return {"type": "http.request", "body": b"", "more_body": False}
            m = msgs.pop(0)
            if isinstance(m, Exception):
                raise m
            return m

        async def send(m):
            sent.append(m)

        asyncio.run(mw(scope, receive, send))
        return scope, sent

    def test_fleet_control_plane_document_error(self):
        app = BodyApp()
        mw = self.mw(app)
        with mock.patch.object(self.state, "document", side_effect=RuntimeError("db err")):
            _, sent = self.drive_request(mw, "/v1/ferry/fleet", method="GET")
            start, payload = collect(sent)
            self.assertEqual(start["status"], 503)

    def test_fleet_control_plane_read_body_none(self):
        app = BodyApp()
        mw = self.mw(app)
        scope = {"type": "http", "path": "/v1/ferry/fleet", "method": "POST",
                 "client": ("127.0.0.1", 5000), "headers": []}
        async def failing_receive():
            raise RuntimeError("disconnected")
        sent = []
        async def send(m):
            sent.append(m)
        asyncio.run(mw(scope, failing_receive, send))
        start, payload = collect(sent)
        self.assertEqual(start["status"], 400)

    def test_fleet_control_plane_invalid_fleet_type(self):
        app = BodyApp()
        mw = self.mw(app)
        _, sent = self.drive_request(mw, "/v1/ferry/fleet", method="POST", raw=b'{"fleet": 123}')
        start, _ = collect(sent)
        self.assertEqual(start["status"], 400)

    def test_fleet_control_plane_set_selection_error(self):
        app = BodyApp()
        mw = self.mw(app)
        with mock.patch.object(self.state, "set_selection", side_effect=RuntimeError("write fail")):
            _, sent = self.drive_request(mw, "/v1/ferry/fleet", method="POST", raw=b'{"fleet": "domestic"}')
            start, _ = collect(sent)
            self.assertEqual(start["status"], 503)

    def test_chains_control_plane_post_method(self):
        app = BodyApp()
        mw = self.mw(app)
        _, sent = self.drive_request(mw, "/v1/ferry/chains", method="POST")
        start, _ = collect(sent)
        self.assertEqual(start["status"], 405)

    def test_promote_preview_methods_and_errors(self):
        app = BodyApp()
        mw = self.mw(app)
        # GET on preview -> 405
        _, sent = self.drive_request(mw, "/v1/ferry/promote/preview", method="GET")
        self.assertEqual(collect(sent)[0]["status"], 405)

        # body receive failure -> 400
        scope = {"type": "http", "path": "/v1/ferry/promote/preview", "method": "POST",
                 "client": ("127.0.0.1", 5000), "headers": []}
        async def failing_receive():
            raise RuntimeError("disconnected")
        sent = []
        async def send(m):
            sent.append(m)
        asyncio.run(mw(scope, failing_receive, send))
        self.assertEqual(collect(sent)[0]["status"], 400)

        # invalid JSON -> 400
        _, sent = self.drive_request(mw, "/v1/ferry/promote/preview", method="POST", raw=b"bad")
        self.assertEqual(collect(sent)[0]["status"], 400)

        # router None -> 503
        with mock.patch("ferry_front._live_router", return_value=None):
            _, sent = self.drive_request(mw, "/v1/ferry/promote/preview", method="POST", raw=b'{"lane": "a", "hop": "b"}')
            self.assertEqual(collect(sent)[0]["status"], 503)

        # validate_promote errs -> 409
        mock_router = mock.Mock()
        with mock.patch("ferry_front._live_router", return_value=mock_router):
            with mock.patch("ferry_front.validate_promote", return_value=["err1"]):
                _, sent = self.drive_request(mw, "/v1/ferry/promote/preview", method="POST", raw=b'{"lane": "a", "hop": "b"}')
                self.assertEqual(collect(sent)[0]["status"], 409)

    def test_promote_methods_and_errors(self):
        app = BodyApp()
        mw = self.mw(app)
        # GET on promote -> 405
        _, sent = self.drive_request(mw, "/v1/ferry/promote", method="GET")
        self.assertEqual(collect(sent)[0]["status"], 405)

        # body receive failure -> 400
        scope = {"type": "http", "path": "/v1/ferry/promote", "method": "POST",
                 "client": ("127.0.0.1", 5000), "headers": []}
        async def failing_receive():
            raise RuntimeError("disconnected")
        sent = []
        async def send(m):
            sent.append(m)
        asyncio.run(mw(scope, failing_receive, send))
        self.assertEqual(collect(sent)[0]["status"], 400)

        # invalid JSON -> 400
        _, sent = self.drive_request(mw, "/v1/ferry/promote", method="POST", raw=b"bad")
        self.assertEqual(collect(sent)[0]["status"], 400)

        # router None -> 503
        with mock.patch("ferry_front._live_router", return_value=None):
            _, sent = self.drive_request(mw, "/v1/ferry/promote", method="POST", raw=b'{"lane": "a", "hop": "b"}')
            self.assertEqual(collect(sent)[0]["status"], 503)

        # service_promote ok=False -> 409
        mock_router = mock.Mock()
        with mock.patch("ferry_front._live_router", return_value=mock_router):
            with mock.patch("ferry_front.service_promote", return_value=(False, ["err1"], None)):
                _, sent = self.drive_request(mw, "/v1/ferry/promote", method="POST", raw=b'{"lane": "a", "hop": "b"}')
                self.assertEqual(collect(sent)[0]["status"], 409)

    def test_reorder_methods_and_errors(self):
        app = BodyApp()
        mw = self.mw(app)
        # GET on reorder -> 405
        _, sent = self.drive_request(mw, "/v1/ferry/reorder", method="GET")
        self.assertEqual(collect(sent)[0]["status"], 405)

        # body receive failure -> 400
        scope = {"type": "http", "path": "/v1/ferry/reorder", "method": "POST",
                 "client": ("127.0.0.1", 5000), "headers": []}
        async def failing_receive():
            raise RuntimeError("disconnected")
        sent = []
        async def send(m):
            sent.append(m)
        asyncio.run(mw(scope, failing_receive, send))
        self.assertEqual(collect(sent)[0]["status"], 400)

        # invalid JSON -> 400
        _, sent = self.drive_request(mw, "/v1/ferry/reorder", method="POST", raw=b"bad")
        self.assertEqual(collect(sent)[0]["status"], 400)

        # router None -> 503
        with mock.patch("ferry_front._live_router", return_value=None):
            _, sent = self.drive_request(mw, "/v1/ferry/reorder", method="POST", raw=b'{"order": {"a": ["a", "b"]}}')
            self.assertEqual(collect(sent)[0]["status"], 503)

    def test_catalogue_forwards_unknown_asgi_message(self):
        async def custom_app(scope, receive, send):
            await send({"type": "http.response.custom", "val": 123})
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
            await send({"type": "http.response.body", "body": b'{"object":"list","data":[]}', "more_body": False})

        mw = LaneCatalogueFilter(custom_app, frozenset({"orch"}))
        _, sent = self.drive_request(mw, "/v1/models", method="GET")
        types = [m["type"] for m in sent]
        self.assertIn("http.response.custom", types)

    def test_read_body_receive_failure_in_inference(self):
        app = BodyApp()
        mw = self.mw(app)
        scope = {"type": "http", "path": "/v1/chat/completions", "method": "POST",
                 "client": ("127.0.0.1", 5000), "headers": []}
        async def failing_receive():
            raise RuntimeError("disconnected")
        sent = []
        async def send(m):
            sent.append(m)
        asyncio.run(mw(scope, failing_receive, send))
        start, payload = collect(sent)
        self.assertEqual(start["status"], 400)

    def test_inference_metrics_module_failure(self):
        app = BodyApp()
        mw = self.mw(app)
        with mock.patch.dict(os.environ, {"FERRY_EVENTS": "1"}):
            with mock.patch("ferry_front._metrics_module", side_effect=RuntimeError("no metrics")):
                _, sent = self.drive_request(mw, "/v1/chat/completions", method="POST", raw=b'{"model": "domestic.flash"}')
                self.assertEqual(collect(sent)[0]["status"], 200)

    def test_fleet_rewrite_comply_and_reparse_failure(self):
        app = BodyApp()
        mw = self.mw(app)
        comply_mock = mock.Mock(side_effect=RuntimeError("comply broke"))
        orig_loads = json.loads
        calls = [0]
        def custom_loads(b):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError("second load broke")
            return orig_loads(b)

        with mock.patch("ferry_front._comply_fn", return_value=comply_mock):
            with mock.patch("json.loads", side_effect=custom_loads):
                _, sent = self.drive_request(mw, "/v1/chat/completions", method="POST", raw=b'{"tools": []}')
                self.assertEqual(collect(sent)[0]["status"], 200)

    def test_fleet_rewrite_scope_warnings_set_failure(self):
        app = BodyApp()
        mw = self.mw(app)
        with mock.patch.dict(os.environ, {"FERRY_EVENTS": "1"}):
            with mock.patch("ferry_front._tap", return_value=mock.Mock()):
                class BadScope(dict):
                    def __setitem__(self, k, v):
                        if k == FF.SCHEMA_WARNINGS_KEY:
                            raise RuntimeError("cannot set warnings")
                        super().__setitem__(k, v)
                scope = BadScope({"type": "http", "path": "/v1/chat/completions", "method": "POST",
                                 "client": ("127.0.0.1", 5000), "headers": []})
                msgs = [{"type": "http.request", "body": b'{"model": "domestic.flash"}', "more_body": False}]
                sent = []
                async def receive():
                    return msgs.pop(0) if msgs else {"type": "http.request", "body": b"", "more_body": False}
                async def send(m):
                    sent.append(m)
                asyncio.run(mw(scope, receive, send))
                self.assertEqual(collect(sent)[0]["status"], 200)

    def test_fleet_rewrite_resolve_model_generic_exception(self):
        app = BodyApp()
        mw = self.mw(app)
        with mock.patch("ferry_front.resolve_model", side_effect=Exception("wild error")):
            with mock.patch("ferry_front._fleet_warn") as m_warn:
                _, sent = self.drive_request(mw, "/v1/chat/completions", method="POST", raw=b'{"model": "flash"}')
                self.assertEqual(collect(sent)[0]["status"], 200)
                m_warn.assert_called_once()

    def test_fleet_rewrite_json_dumps_failure(self):
        app = BodyApp()
        mw = self.mw(app)
        with mock.patch("json.dumps", side_effect=RuntimeError("dumps broke")):
            _, sent = self.drive_request(mw, "/v1/chat/completions", method="POST", raw=b'{"model": "flash"}')
            self.assertEqual(collect(sent)[0]["status"], 200)

    def test_fleet_rewrite_replay_second_call(self):
        scope = {"type": "http", "path": "/v1/chat/completions", "method": "POST",
                 "client": ("127.0.0.1", 5000), "headers": []}
        msgs = [{"type": "http.request", "body": b'{"model": "flash"}', "more_body": False},
                {"type": "http.request", "body": b"second", "more_body": False}]
        async def receive():
            return msgs.pop(0)
        async def test_app(sc, rec, send):
            msg1 = await rec()
            msg2 = await rec()
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": msg2["body"], "more_body": False})
        mw_test = LaneCatalogueFilter(test_app, frozenset(), fleets=FLEETS, state=self.state)
        sent = []
        async def send(m):
            sent.append(m)
        asyncio.run(mw_test(scope, receive, send))
        self.assertEqual(collect(sent)[1], b"second")

    def test_catalogue_fleet_generic_exception(self):
        app = BodyApp()
        mw = self.mw(app)
        with mock.patch.object(self.state, "selection_for", side_effect=Exception("weird fail")):
            with mock.patch("ferry_front._fleet_warn") as m_warn:
                fleet = mw._catalogue_fleet(
                    {"headers": [], "client": ("127.0.0.1", 5000)})
                self.assertIsNone(fleet)
                m_warn.assert_called_once()

    def test_stripping_and_tapped_strip_headers_failure(self):
        app = BodyApp()
        mw = self.mw(app)
        with mock.patch("ferry_front._strip_headers", side_effect=RuntimeError("strip fail")):
            with mock.patch("ferry_front.strip_headers_enabled", return_value=True):
                # _stripping error branch
                _, sent = self.drive_request(mw, "/v1/chat/completions", method="POST",
                                             raw=b'{"model": "domestic.flash"}', client=("192.168.1.100", 5000))
                self.assertEqual(collect(sent)[0]["status"], 200)

                # _tapped error branch (with FERRY_EVENTS=1)
                with mock.patch.dict(os.environ, {"FERRY_EVENTS": "1"}):
                    _, sent = self.drive_request(mw, "/v1/chat/completions", method="POST",
                                                 raw=b'{"model": "domestic.flash"}', client=("192.168.1.100", 5000))
                    self.assertEqual(collect(sent)[0]["status"], 200)


class TestMainWorkersAndRunpy(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.home = self.dir.name

    def test_main_multi_workers_prepares_multiproc(self):
        import types
        seen = {}
        fake = types.ModuleType("uvicorn")
        fake.run = lambda *a, **kw: seen.update(prom=os.environ.get("PROMETHEUS_MULTIPROC_DIR"))
        out = io.StringIO()
        os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
        with mock.patch.dict(os.environ, {"HOME": self.home}, clear=False):
            sys.modules["uvicorn"] = fake
            try:
                with mock.patch("sys.stdout", out):
                    rc = FF.main(["--config", "x.yaml", "--port", "8095", "--workers", "2"])
            finally:
                sys.modules.pop("uvicorn", None)
        self.assertEqual(rc, 0)
        prom_dir = seen.get("prom") or ""
        self.assertTrue(os.path.exists(prom_dir))
        self.assertIn("ferry-prom-multiproc-8095", prom_dir)
        import shutil
        shutil.rmtree(prom_dir, ignore_errors=True)
        os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)

    def test_runpy_main_module(self):
        import runpy
        import types
        front_path = os.path.join(REPO, "front", "ferry_front.py")
        fake_uvicorn = types.ModuleType("uvicorn")
        fake_uvicorn.run = lambda *a, **kw: None
        with tempfile.TemporaryDirectory() as td:
            cfg = os.path.join(td, "cfg.yaml")
            with open(cfg, "w") as f:
                f.write("model_list: []\n")
            with mock.patch.dict(os.environ, {"HOME": td}, clear=False):
                with mock.patch.dict(sys.modules, {"uvicorn": fake_uvicorn}):
                    with mock.patch("sys.argv", ["ferry_front.py", "--config", cfg, "--port", "8099"]):
                        with mock.patch("sys.stdout", io.StringIO()):
                            with self.assertRaises(SystemExit) as cm:
                                runpy.run_path(front_path, run_name="__main__")
                            self.assertEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)

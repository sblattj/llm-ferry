"""litellm's proxy app with the lane catalogue filtered.

WHY THIS EXISTS

`/v1/models` advertises every real `model_name` in the config, which on the
ferry stack means the fallback deployments as well as the named lanes. That is
not cosmetic. `router_settings.fallbacks` is keyed by model group: `flash` has
an entry, `flash-luna` does not. A client that picks a fallback hop out of a
model list gets a single provider with nothing behind it — the exact opposite of
what the `flash` lane exists to provide, and it fails only when that hop is
down, which is the case the chain was built for.

litellm has no config-only fix. `hidden` is honoured for `model_group_alias`
entries ONLY (litellm/router.py, both the model-group-info and model-list
paths); a deployment's `model_info` is never consulted for it, and
`litellm.public_model_groups` sets a flag on `/model_group/info` without
filtering `/v1/models`. Per-key model access would work but needs the DB-backed
virtual-key layer, and ferry serves one shared static key.

WHAT THIS DOES

Wraps litellm's own FastAPI app in pure ASGI middleware. A lane declares itself
with `model_info: {public: true}` in the route config (`model_info` is
`extra: allow`, so litellm accepts and ignores the key). Anything not so marked
is dropped from the catalogue.

Inference requests are buffered once for fleet resolution and tool-schema
repairs. Responses stream directly through pure ASGI sends. When event logging
is enabled, a bounded passive parser observes timing and usage without retaining
or rewriting response text. This is deliberately not BaseHTTPMiddleware.

FAIL-OPEN, ALWAYS. A hop visible in the catalogue is a routing wart. A front
door that refuses to answer is an outage. Every failure mode here — an
unreadable config, no lane marked public, a body that is not the JSON we expect
— returns the upstream response untouched. The one deliberate exception is
startup with fleets configured: a corrupt fleets.json stops build_app with the
path in the message (spec §4), because a front door that silently serves the
wrong fleet is worse than one that refuses to start.
"""
from __future__ import annotations

import asyncio
import hmac
import importlib.machinery
import importlib.util
import ipaddress
import json
import os
import re
import sys
import tempfile
import time
import urllib.parse
import uuid

MODEL_LIST_PATHS = frozenset({"/v1/models", "/models"})

# Only an actual inference call is an event. This is an ALLOWLIST on purpose: a
# denylist of health/metrics paths would have to keep pace with litellm's route
# table, and anything it missed becomes silent noise. Caught by a live run,
# 2026-08-30 — /health/liveliness was producing a lane:"unknown" event, and both
# ferry-dash and the exporter poll it every 5s, so the feed would have been
# roughly 17k junk records a day.
INFERENCE_PATH_PREFIXES = (
    "/v1/chat/completions", "/chat/completions",
    "/v1/completions", "/completions",
    "/v1/messages", "/messages",
    "/v1/responses", "/responses",
    "/v1/embeddings", "/embeddings",
)
# Gemini-native generate: the lane is the PATH segment, not a body key.
# litellm 1.99 serves /v1beta/models/{model_name:path}:generateContent and
# passes model_name as the endpoint's `model`, which beats data["model"]
# (proxy/google_endpoints/endpoints.py, common_request_processing.py), so the
# path is the one place the front may read, check and rewrite the lane. One
# segment with no ':' (a whole-path fullmatch): `a/b` and `x:countTokens`
# style lanes are not lanes. countTokens and every other /v1beta route stay
# out: they are neither metered nor admitted for device keys.
GEMINI_GENERATE_RE = re.compile(
    r"/v1beta/models/(?P<lane>[^/:]+):(?P<action>generateContent|streamGenerateContent)")


def gemini_lane(path):
    """The lane named by a Gemini-native generate path, or None."""
    match = GEMINI_GENERATE_RE.fullmatch(path or "")
    return match.group("lane") if match else None


def is_inference_path(path: str) -> bool:
    """Whether this path is a served model call worth an event."""
    if not path or path in MODEL_LIST_PATHS:
        return False
    if gemini_lane(path) is not None:
        return True
    return any(path.startswith(p) for p in INFERENCE_PATH_PREFIXES)


# ── lane-name confidentiality ────────────────────────────────────────────────
# litellm restamps the response body's `"model"` to the client-requested lane
# name (1.99.0: `_override_openai_response_model` / `_restamp_streaming_chunk_model`),
# so the body already honours the lane abstraction. The HEADERS do not: every
# response carries x-litellm-model-name (the real provider model, e.g.
# "chatgpt/responses/gpt-5.6-sol"), -model-api-base (the provider URL), -model-id, and
# -model-group. litellm emits them unconditionally in get_custom_headers with no
# config toggle, so hiding them is a wrapper job.
#
# We strip the four IDENTITY headers plus the whole llm_provider-* family, on
# inference paths only, and only for clients that are not on this host. The
# llm_provider-* headers are the upstream provider's own response headers
# forwarded with a prefix (litellm get_custom_headers): `llm_provider-server:
# cloudflare`, a set-cookie whose Domain names the vendor (`<vendor>.com`), the
# Cloudflare ray id + PoP — the same identity leak one layer down.
#
# What we deliberately KEEP, because consumers use it for optimization:
#   - prompt caching: lives in the BODY (usage.cached_tokens /
#     cache_read_input_tokens / prompt_tokens_details), not headers — unaffected.
#   - rate-limit / backoff hints: llm_provider-x-ratelimit-*,
#     llm_provider-retry-after, and any plain retry-after. A client that backs
#     off on 429s (opencode does) reads these; stripping them would turn a
#     clean backoff into hammering.
#   - x-litellm cost/timing headers (response-cost, duration-ms, …): no identity.
# The event tap reads the SAME headers off http.response.start before the
# strip, so ferry's observability (lib/ferry_events.py) keeps full attribution.
# The loopback exemption is for ferry-dash's probe_backends, which reads
# x-litellm-model-name over 127.0.0.1 to show which deployment answered.
STRIP_RESPONSE_HEADERS = frozenset({
    b"x-litellm-model-name",
    b"x-litellm-model-id",
    b"x-litellm-model-api-base",
    b"x-litellm-model-group",
})

# Within the llm_provider-* family, these substrings mark a header worth keeping:
# rate-limit windows and retry hints that drive client backoff.
_KEEP_PROVIDER_SUBSTRINGS = (b"ratelimit", b"rate-limit", b"retry-after")


def _strip_header(name: bytes) -> bool:
    """Whether a response header name should be hidden from an off-host client."""
    n = name.lower()
    if n in STRIP_RESPONSE_HEADERS:
        return True
    if n.startswith(b"llm_provider-") or n.startswith(b"llm-provider-"):
        return not any(s in n for s in _KEEP_PROVIDER_SUBSTRINGS)
    if n == b"retry-after":
        return False
    return False

_LOOPBACK_CLIENTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})


def _is_loopback_client(scope) -> bool:
    client = scope.get("client")
    return bool(client) and client[0] in _LOOPBACK_CLIENTS


def _strip_headers(message):
    """Return the http.response.start message minus the identity headers."""
    headers = [(k, v) for k, v in message.get("headers", [])
               if not _strip_header(k)]
    out = dict(message)
    out["headers"] = headers
    return out


def strip_headers_enabled() -> bool:
    """On by default; FERRY_STRIP_HEADERS=0/off disables (a client that greps
    the headers for debugging can opt back in)."""
    return (os.environ.get("FERRY_STRIP_HEADERS") or "1").strip().lower() not in (
        "0", "off", "false", "no")

# ── fallback-chain hot-swap ────────────────────────────────────────────────
# Reordering a lane's fallbacks must not need `ferry reload`: restarting the
# front door drops every in-flight request, while a reorder is one list
# assignment on litellm's Router. litellm reads router.fallbacks per REQUEST
# (router.py: `kwargs.get("fallbacks", self.fallbacks)` inside the call path),
# so swapping the attribute is live for the very next request — no restart, no
# dropped connections, in-flight requests keep the old chain to completion.
#
# The write half is atomic: every lane in the request is validated against the
# CURRENT router state first, and only when all lanes pass does any assignment
# happen — a rejected reorder changes nothing. Validation is the same three
# rules litellm itself enforces at Router boot plus the ferry lane rule:
# every hop must be a model_name the router serves, no hop twice, a lane never
# its own fallback. Unknown hops are REFUSED, never skipped: litellm's boot
# validator raises on a bad chain, so silently accepting one here would drift
# the live state away from anything the config could produce.
#
# Control surface: GET /v1/ferry/chains reads the live chains, POST
# /v1/ferry/reorder writes them. Loopback-only (same rule as the dash's header
# exemption): these mutate routing, so the LAN never reaches them. This
# middleware WRAPS litellm, so it runs first and answers these paths itself:
# litellm's auth never sees them. The only gates are the front door's own —
# the credential check at the top of LaneCatalogueFilter.__call__ (which
# refuses a bad fk- key) and the loopback test; no bearer is required.
# Paths are /v1/ferry/* on purpose: is_inference_path has no /v1/ferry prefix,
# so the event tap never records a reorder as a served request.
REORDER_CHAINS_PATH = "/v1/ferry/chains"
REORDER_PATH = "/v1/ferry/reorder"


def _live_router():
    """The running proxy's Router, or None (tests, import without boot).

    Imported lazily: this module loads without litellm installed (the unit
    tests import it offline), and at import time the proxy has not built its
    router yet anyway. The global lives on litellm.proxy.proxy_server, which
    is where cmd_reload's process already keeps it."""
    try:
        from litellm.proxy import proxy_server
        return proxy_server.llm_router
    except Exception:
        return None


def parse_reorder_body(raw: bytes):
    """(chains, error) from a POST /v1/ferry/reorder body.

    Accepts the dash's unified order shape ({order: {lane: [primary, ...]}})
    and the bare chains shape ({chains: {lane: [...]}}). Anything else is a
    400 with the reason, never a guess: an order whose position 0 is not the
    lane itself would silently re-point the primary if coerced."""
    try:
        doc = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        return None, "body is not JSON"
    if not isinstance(doc, dict):
        return None, "body must be a JSON object"
    if isinstance(doc.get("order"), dict):
        chains = {}
        for lane, seq in doc["order"].items():
            if not isinstance(seq, list):
                return None, "order[%r] must be a list" % (lane,)
            if not seq:
                return None, "order[%r] may not be empty" % (lane,)
            if seq[0] != lane:
                return None, (
                    "primary changes not yet supported: %r would become the "
                    "primary of lane %r" % (seq[0], lane))
            chains[lane] = list(seq[1:])
        return chains, None
    if isinstance(doc.get("chains"), dict):
        chains = doc["chains"]
        for lane, seq in chains.items():
            if not isinstance(seq, list):
                return None, "chains[%r] must be a list of model names" % (lane,)
            if any(not isinstance(h, str) for h in seq):
                return None, "chains[%r] must be a list of model names" % (lane,)
        return {lane: list(seq) for lane, seq in chains.items()}, None
    return None, "body needs an 'order' or 'chains' object"


def validate_reorder(chains, router_names) -> list:
    """Every reason to refuse a hot-swap, as human-readable strings.

    router_names is the set of model_names the live proxy serves — NOT the
    file's groups: the router is the thing that will execute the chain, so a
    hop it does not know would be skipped silently at 2am, exactly the failure
    validate_chains guards against for the file path."""
    errs = []
    for lane, seq in chains.items():
        if lane not in router_names:
            errs.append("lane %r is not served by the running proxy" % (lane,))
            continue
        if lane in seq:
            errs.append("lane %r lists itself as its own fallback" % (lane,))
        seen = set()
        for hop in seq:
            if hop not in router_names:
                errs.append("hop %r (in %s) is not served by the running proxy"
                            % (hop, lane))
            if hop in seen:
                errs.append("hop %r appears twice in %s" % (hop, lane))
            seen.add(hop)
    return errs


def chain_signature(router) -> list:
    """The router's live fallbacks as a sorted [[lane, hops]] list.

    Sorted so two workers serving the same chains produce the same body, and a
    list (not a dict) so the GET response has a stable key order to eyeball."""
    out = []
    for entry in getattr(router, "fallbacks", None) or []:
        if isinstance(entry, dict):
            for lane, hops in entry.items():
                out.append([lane, list(hops)])
    out.sort()
    return out


def service_reorder(router, chains):
    """Validate-then-assign on the live router. Returns (ok, errors).

    The all-or-nothing half: validation runs over EVERY lane before the first
    assignment, so a three-lane reorder with one bad hop leaves all three
    chains exactly as they were. Assignment keeps litellm's own shape —
    [{lane: hops}] — so anything downstream reading router.fallbacks sees what
    a boot from the same config would have built."""
    names = set(getattr(router, "model_group_alias", None) or {})
    try:
        groups = router.get_model_groups() if hasattr(router, "get_model_groups") else []
        names.update(g if isinstance(g, str) else g.get("model_name", "") for g in groups or [])
    except Exception:
        pass
    if not names:
        try:
            names.update(d.get("model_name", "") for d in
                         (getattr(router, "model_list", None) or [])
                         if isinstance(d, dict))
        except Exception:
            pass
    names.discard("")
    errs = validate_reorder(chains, names)
    if errs:
        return False, errs
    live = {lane: list(hops) for entry in (router.fallbacks or [])
            if isinstance(entry, dict) for lane, hops in entry.items()}
    live.update(chains)
    router.fallbacks = [{lane: hops} for lane, hops in live.items()]
    return True, []


# ── primary hot-swap ───────────────────────────────────────────────────────
# A reorder only moves the TAIL (positions 1..n); the primary (position 0) is
# a deployment's own model_name, and "promoting" a fallback used to mean
# ferry reload. It no longer does, and the operation is NOT a params-reseat
# but a BACKEND SWAP between the two names: the lane's deployment and the
# hop's deployment trade litellm_params (each under a FRESH id), names and
# chains untouched.
#
# The swap shape is what makes it safe. A reseat (hop params under the lane
# name, old primary deleted) would orphan the demoted backend: re-adding it
# under the lane's own name is a self-fallback, and inventing a new name for
# it breaks every chain referencing the old ones. A swap loses nothing: after
# promoting flash-luna to flash, flash's chain [flash-luna] still resolves —
# that hop now serves the demoted Gemini backend, so the effective order is
# Luna -> Gemini with zero chain edits. Cross-lane side effect is symmetric
# and honest: every OTHER chain naming the hop would get the demoted backend
# in that slot too. The current template gives each fallback its own lane
# name, while super-flash has no fallback. The mechanism still applies when
# two chains name the same hop — and the dash shows model strings from
# the file, so after the file echo the new mapping is VISIBLE.
#
# litellm resolves the primary per REQUEST (_get_all_deployments reads
# model_name_to_deployment_indices -> model_list[idx] fresh on every call),
# and upsert/delete_deployment maintain every index they touch, so the swap
# is live for the very next request — in-flight requests finish on the old
# backend; only the already-picked attempt keeps it.
#
# THE ONE RULE, from the per-worker-state audit: every id-keyed cache
# (cooldowns, allowed-fails, usage counters, provider SDK clients) is keyed
# by model_info.id. BOTH backends move, so BOTH arrive under fresh ids —
# service_promote mints (or freshness-checks) two ids, one per name.
#
# Same shape as service_reorder: (ok, errors, ids), validate-everything-
# first, and the file writer MUST echo the swap into litellm.yaml's
# model_list — litellm re-reads the config on reconcile and would evict a
# memory-only swap, and the dash parses the file. The dash applies
# file-first-then-live with the SAME ids, so any failure converges via
# restart instead of diverging.
PROMOTE_CHAINS_PATH = "/v1/ferry/promote/preview"
PROMOTE_PATH = "/v1/ferry/promote"


def _deployment_dict(router, model_name):
    """The live deployment dict backing a lane, or None.

    get_deployment_by_model_group_name returns the FIRST deployment for the
    group — which is the primary by construction (one deployment per lane in
    this config; a pooled lane promotes its first member, same as serving)."""
    try:
        dep = router.get_deployment_by_model_group_name(model_name)
    except Exception:
        return None
    if dep is None:
        return None
    try:
        return dep.to_json(exclude_none=True) if hasattr(dep, "to_json") else dict(dep)
    except Exception:
        return None


def _mint_promote_id(name):
    import datetime
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return "%s-promoted-%s" % (name, ts)


def _fresh_promote_id(candidate, taken):
    """Whether a caller-supplied promote id is safe to use.

    Fresh means: a non-empty string that is not any deployment id the live
    router currently serves. Anything else inherits id-keyed state (cooldowns,
    usage, provider clients) and is refused."""
    return (isinstance(candidate, str) and bool(candidate)
            and candidate not in taken)


def parse_promote_body(raw: bytes):
    """(lane, hop, ids, error) from a POST /v1/ferry/promote body.

    {lane, hop}: swap the backends behind the two names. The hop must already
    be in the lane's live CHAIN — promotion never invents a backend, it only
    re-seats one the chain already trusts. Optional {lane_id, hop_id}: the ids
    the swapped deployments will serve under — used ONLY by the dash's
    file-first apply, which mints them, writes them into litellm.yaml, then
    sends the same ones so file and router agree. A caller-supplied id that
    is already live is refused (it would inherit that deployment's cooldowns,
    usage, and provider client); omitted ids are minted server-side.
    Anything else is a 400/409, never a guess about which provider string
    the caller meant."""
    try:
        doc = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
    except Exception:
        return None, None, None, "body is not JSON"
    if not isinstance(doc, dict):
        return None, None, None, "body must be a JSON object"
    lane, hop = doc.get("lane"), doc.get("hop")
    if not isinstance(lane, str) or not lane:
        return None, None, None, "body needs a 'lane' string"
    if not isinstance(hop, str) or not hop:
        return None, None, None, "body needs a 'hop' string"
    if lane == hop:
        return None, None, None, "lane %r is already its own primary" % (lane,)
    ids = {k: doc.get(k) for k in ("lane_id", "hop_id")
           if isinstance(doc.get(k), str) and doc.get(k)}
    return lane, hop, ids, None


def _live_ids(router) -> set:
    """Every model_info.id the live router currently serves."""
    out = set()
    try:
        for d in getattr(router, "model_list", None) or []:
            info = (d.get("model_info") if isinstance(d, dict)
                    else getattr(d, "model_info", None)) or {}
            ident = info.get("id") if isinstance(info, dict) else getattr(info, "id", None)
            if ident:
                out.add(ident)
    except Exception:
        pass
    return out


def validate_promote(router, lane, hop, ids=None) -> list:
    """Every reason to refuse a primary swap, as human-readable strings."""
    errs = []
    lane_dep = _deployment_dict(router, lane)
    if lane_dep is None:
        errs.append("lane %r is not served by the running proxy" % (lane,))
        return errs
    hop_dep = _deployment_dict(router, hop)
    if hop_dep is None:
        errs.append("hop %r is not served by the running proxy — promotion "
                    "only re-seats a backend the proxy already runs" % (hop,))
        return errs
    if ((lane_dep.get("model_info") or {}).get("id") ==
            (hop_dep.get("model_info") or {}).get("id")):
        errs.append("lane %r and hop %r share one deployment — nothing to swap"
                    % (lane, hop))
    chain = [h for entry in (getattr(router, "fallbacks", None) or [])
             if isinstance(entry, dict) for l, hs in entry.items()
             if l == lane for h in hs]
    if hop not in chain:
        errs.append("hop %r is not in %s's fallback chain — promote only "
                    "moves a trusted hop, never an unlisted backend" % (hop, lane))
    taken = _live_ids(router)
    for key in ("lane_id", "hop_id"):
        cand = (ids or {}).get(key)
        if cand is not None and not _fresh_promote_id(cand, taken):
            errs.append("%r %r is already served — a reused id inherits that "
                        "deployment's cooldowns, usage, and provider client"
                        % (key, cand))
    return errs


def service_promote(router, lane, hop, ids=None):
    """Swap the backends behind lane and hop. Returns (ok, errors, id_map).

    Upsert BOTH swapped deployments under fresh ids, THEN evict both old ids:
    neither lane is ever without a backend if an add throws. Chains are
    untouched — the demoted backend keeps serving under the HOP's name, so
    the lane's existing chain order stays meaningful with zero edits.
    id_map {lane: fresh_lane_id, hop: fresh_hop_id} is returned so the file
    writer echoes the SAME ids — the live router and the file must agree, or
    the dash misattributes hops and the next reconcile evicts the swap."""
    errs = validate_promote(router, lane, hop, ids)
    if errs:
        return False, errs, None
    lane_dep = _deployment_dict(router, lane)
    hop_dep = _deployment_dict(router, hop)
    old_lane_id = (lane_dep.get("model_info") or {}).get("id")
    old_hop_id = (hop_dep.get("model_info") or {}).get("id")
    if not old_lane_id or not old_hop_id:
        return False, ["both deployments need a model_info.id to evict"], None
    ids = ids or {}
    fresh_lane = ids.get("lane_id") or _mint_promote_id(lane)
    fresh_hop = ids.get("hop_id") or _mint_promote_id(hop)
    if fresh_lane == fresh_hop:
        return False, ["lane_id and hop_id must differ"], None
    lane_params = dict(hop_dep.get("litellm_params") or {})
    hop_params = dict(lane_dep.get("litellm_params") or {})
    lane_info = dict(lane_dep.get("model_info") or {})
    hop_info = dict(hop_dep.get("model_info") or {})
    lane_info["id"] = fresh_lane
    hop_info["id"] = fresh_hop
    try:
        # The Deployment import is local so this module still imports without
        # litellm installed (the offline unit tests).
        try:
            from litellm.types.router import Deployment
            mk = lambda name, params, info: Deployment(
                model_name=name, litellm_params=params, model_info=info)
        except Exception:
            mk = lambda name, params, info: type("NewDeployment", (), {
                "model_name": name, "litellm_params": params,
                "model_info": info})()
        router.upsert_deployment(deployment=mk(lane, lane_params, lane_info))
        router.upsert_deployment(deployment=mk(hop, hop_params, hop_info))
        router.delete_deployment(id=old_lane_id)
        router.delete_deployment(id=old_hop_id)
    except Exception as e:
        return False, ["primary swap failed: %s: %s" % (type(e).__name__, e)], None
    return True, [], {"lane": fresh_lane, "hop": fresh_hop}


# ── the event tap ──────────────────────────────────────────────────────────
# litellm returns the whole per-request attribution record in its RESPONSE
# HEADERS, and nothing in ferry reads it. The proxy log cannot substitute:
# measured 2026-08-29 over 13182 real records, not one of the 13076 lines that
# describe a request names a model at all.
#
# So the tap wraps `send` on the hot path — which this module was written to
# avoid — and the property that must survive is no longer "no wrapper" but "the
# bytes are identical". `lib/ferry-front.test.py` asserts that equivalence
# against a tap-disabled control, and that test is the rollout gate.
#
# `receive` is never wrapped on the response path: the lane comes from a
# RESPONSE header. A bounded passive response parser reads text timing and
# numeric usage; no response text is retained in records or rewritten. The REQUEST body is read once, at the
# same point the fleet rewrite already buffers it — and the front no longer
# just OBSERVES it. Every tool schema matching a rule in lib/ferry_events.py's
# registry is PATCHED to a shape the provider accepts (`array_without_items` ->
# `items: {}`), on every inference request, tap or no tap: the front cannot
# know which fallback hop litellm will pick, and the 2026-09-04 outage was a
# shape Gemini rejects with no response headers at all. The finding still lands
# on the record as `schema_warnings`, now carrying `fixed` per entry, so a lane
# that hangs for ONE client is still traceable to that client's payload instead
# of being booked against the deployment. The RECORD is off unless FERRY_EVENTS
# says otherwise; the PATCH is not.
_TAP = None
_TAP_PATH = None
# Scope key the request-side comply pass writes and the response-side tap
# reads. A scope is per request, so the two ends of one call share it without
# any other state.
SCHEMA_WARNINGS_KEY = "ferry.schema_warnings"


def _events_module():
    """Load lib/ferry_events.py by path — its sibling name has no dot form."""
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "lib", "ferry_events.py")
    spec = importlib.util.spec_from_loader(
        "ferry_events", importlib.machinery.SourceFileLoader("ferry_events", path))
    module = importlib.util.module_from_spec(spec)
    sys.modules["ferry_events"] = module
    spec.loader.exec_module(module)
    return module


def _metrics_module():
    """One process-wide module: middleware and adapter share its ContextVar."""
    name = "ferry_metrics"
    if name not in sys.modules:
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "lib", "ferry_metrics.py")
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(name, None)
            raise
    return sys.modules[name]


def install_reasoning_usage_hook(adapter=None):
    """Observe reasoning before Anthropic translation discards it, if available."""
    try:
        if adapter is None:
            from litellm.llms.anthropic.experimental_pass_through.adapters.transformation import LiteLLMAnthropicMessagesAdapter
            adapter = LiteLLMAnthropicMessagesAdapter
        name = "_translate_openai_usage_to_anthropic_usage_delta"
        original = adapter.__dict__[name].__func__
        if getattr(original, "_ferry_reasoning_hook", False):
            return True
        metrics = _metrics_module()

        def translate(adapter_cls, usage):
            try:
                collector = metrics.CURRENT_METRICS.get()
                if collector is not None:
                    details = (usage.get("completion_tokens_details") if isinstance(usage, dict)
                               else getattr(usage, "completion_tokens_details", None))
                    value = (details.get("reasoning_tokens") if isinstance(details, dict)
                             else getattr(details, "reasoning_tokens", None))
                    if isinstance(value, (int, float)) and not isinstance(value, bool):
                        collector.observe_openai_usage({
                            "completion_tokens_details": {"reasoning_tokens": value}})
            except Exception:
                pass
            return original(adapter_cls, usage)

        translate._ferry_reasoning_hook = True
        setattr(adapter, name, classmethod(translate))
        return True
    except Exception:
        print("ferry: optional reasoning usage hook unavailable", file=sys.stderr)
        return False


# ── Gemini-native usage ─────────────────────────────────────────────────────
# Gemini-native generate reports `usageMetadata`, not OpenAI `usage`, so the
# shared collector (lib/ferry_metrics.py) sees no tokens there. The subclass
# below maps it, for both the JSON body and each SSE frame. Semantics (Gemini
# API reference, UsageMetadata): totalTokenCount = prompt + tool-use prompt +
# thoughts + candidates, so thoughtsTokenCount is NOT inside
# candidatesTokenCount: output = candidates + thoughts, input = prompt +
# tool-use prompt. Should a provider fold thoughts into candidates (the total
# balances without them), thoughts are not added twice. Native streams repeat
# CUMULATIVE usage on every frame, so the last frame wins (the collector
# overwrites, never sums).
#
# litellm's completion adapter (every non-Gemini deployment behind this route)
# streamed 0/0/0 usageMetadata: GenerateContentToCompletionHandler never sets
# stream_options, the proxy only injects include_usage for route_type
# "acompletion" (common_request_processing._stream_usage_tracking_updates),
# and without it CustomStreamWrapper keeps usage off the returned chunks, so
# the adapter's finish chunk maps no usage. install_gemini_stream_usage_hook
# makes the adapter ask for include_usage (the same thing the front already
# forces on metered chat streams). The usage then arrives on a chunk AFTER the
# finish chunk, which the adapter's translate drops (no parts, no finish
# reason), so the hook also hands that chunk's usage straight to the request's
# collector. The adapter's 0/0/0 placeholder frame is not a usage report and
# the collector skips it, so frame order cannot zero the charge. Proved
# against litellm 1.99 in lib/ferry-front-routes.test.py.
_GEMINI_METRICS: dict = {}


def _gemini_count(usage: dict, key: str):
    value = usage.get(key)
    if isinstance(value, (int, float)) and not isinstance(value, bool) \
            and 0 <= value < float("inf"):
        return value
    return None


def gemini_usage(usage):
    """OpenAI-shaped usage from a Gemini `usageMetadata` dict, or None."""
    if not isinstance(usage, dict):
        return None
    prompt = _gemini_count(usage, "promptTokenCount")
    tool = _gemini_count(usage, "toolUsePromptTokenCount")
    cand = _gemini_count(usage, "candidatesTokenCount")
    thoughts = _gemini_count(usage, "thoughtsTokenCount")
    total = _gemini_count(usage, "totalTokenCount")
    cached = _gemini_count(usage, "cachedContentTokenCount")
    out = {}
    if prompt is not None or tool is not None:
        out["prompt_tokens"] = (prompt or 0) + (tool or 0)
    if cand is not None or thoughts is not None:
        inside = bool(thoughts) and cand is not None and total is not None \
            and total == (prompt or 0) + (tool or 0) + cand
        out["completion_tokens"] = (cand or 0) + (0 if inside else (thoughts or 0))
    if thoughts:
        out["completion_tokens_details"] = {"reasoning_tokens": thoughts}
    if cached is not None:
        out["prompt_tokens_details"] = {"cached_tokens": cached}
    return out or None


def _gemini_placeholder(meta) -> bool:
    """litellm's adapter writes {prompt,candidates,total}=0 when it has no
    usage; a real response always counts its prompt."""
    return isinstance(meta, dict) and all(
        _gemini_count(meta, key) == 0 for key in
        ("promptTokenCount", "candidatesTokenCount", "totalTokenCount"))


def _gemini_metrics_class(module):
    """RequestMetrics plus usageMetadata and Gemini candidate text, cached."""
    base = module.RequestMetrics
    cls = _GEMINI_METRICS.get(base)
    if cls is not None:
        return cls

    class GeminiRequestMetrics(base):
        def _document(self, doc):
            if isinstance(doc, list):
                # streamGenerateContent without alt=sse: a JSON array.
                for item in doc:
                    self._document(item)
                return
            super()._document(doc)
            if not isinstance(doc, dict):
                return
            usage = gemini_usage(doc.get("usageMetadata"))
            if usage and not _gemini_placeholder(doc.get("usageMetadata")):
                self.observe_openai_usage(usage)
            candidates = doc.get("candidates")
            for cand in candidates if isinstance(candidates, list) else ():
                content = cand.get("content") if isinstance(cand, dict) else None
                parts = content.get("parts") if isinstance(content, dict) else None
                for part in parts if isinstance(parts, list) else ():
                    if isinstance(part, dict) and not part.get("thought"):
                        self._text(part.get("text"))

    _GEMINI_METRICS[base] = GeminiRequestMetrics
    return GeminiRequestMetrics


def _wrap_once(owner, name, make, static=False):
    original = owner.__dict__[name]
    func = original.__func__ if isinstance(original, staticmethod) else original
    if getattr(func, "_ferry_gemini_hook", False):
        return
    wrapped = make(func)
    wrapped._ferry_gemini_hook = True
    setattr(owner, name, staticmethod(wrapped) if static else wrapped)


def install_gemini_stream_usage_hook(handler=None, adapter=None):
    """Meter litellm's Gemini completion adapter streams.

    1. GenerateContentToCompletionHandler._prepare_completion_kwargs (a
       staticmethod): a streaming call carries stream_options.include_usage.
    2. GoogleGenAIAdapter.translate_streaming_completion_to_generate_content:
       a chunk carrying usage is observed on the request's Gemini collector
       (CURRENT_METRICS); the wire is left as litellm makes it.
    Metering, not observability: installed whether or not the tap is on.
    Idempotent; a missing class is reported, never raised."""
    try:
        if handler is None:
            from litellm.google_genai.adapters.handler import (
                GenerateContentToCompletionHandler as handler)
        if adapter is None:
            from litellm.google_genai.adapters.transformation import (
                GoogleGenAIAdapter as adapter)
        handler.__dict__["_prepare_completion_kwargs"]
        adapter.__dict__["translate_streaming_completion_to_generate_content"]

        def make_prepare(func):
            def prepare(*args, **kwargs):
                out = func(*args, **kwargs)
                try:
                    if isinstance(out, dict) and out.get("stream") is True:
                        options = out.get("stream_options")
                        options = dict(options) if isinstance(options, dict) else {}
                        options["include_usage"] = True
                        out["stream_options"] = options
                except Exception:
                    pass
                return out
            return prepare

        def make_translate(func):
            def translate(self, response, *args, **kwargs):
                try:
                    usage = getattr(response, "usage", None)
                    if usage is None:
                        hidden = getattr(response, "_hidden_params", None)
                        usage = hidden.get("usage") if isinstance(hidden, dict) else None
                    if usage is not None:
                        collector = _metrics_module().CURRENT_METRICS.get(None)
                        if isinstance(collector, tuple(_GEMINI_METRICS.values())):
                            collector.observe_openai_usage(usage)
                except Exception:
                    pass
                return func(self, response, *args, **kwargs)
            return translate

        _wrap_once(handler, "_prepare_completion_kwargs", make_prepare, static=True)
        _wrap_once(adapter, "translate_streaming_completion_to_generate_content",
                   make_translate)
        return True
    except Exception:
        print("ferry: Gemini stream usage hook unavailable", file=sys.stderr)
        return False


def tap_enabled() -> bool:
    return (os.environ.get("FERRY_EVENTS") or "").strip().lower() in (
        "1", "on", "true", "yes")


def reset_tap(path=None) -> None:
    """Test hook: drop any live tap so the next request builds a fresh one."""
    global _TAP, _TAP_PATH
    if _TAP is not None:
        try:
            _TAP.close()
        except Exception:
            pass
    _TAP = None
    _TAP_PATH = path


def tap_flush() -> None:
    if _TAP is not None:
        _TAP.flush()


def _tap():
    """The process-wide EventLog, built lazily so import touches no disk."""
    global _TAP
    if _TAP is None:
        try:
            events = _events_module()
            _TAP = events.EventLog(_TAP_PATH or events.default_path())
            _TAP.record_from_headers = events.record_from_headers
            _TAP.tool_schema_warnings = events.tool_schema_warnings
            _TAP.comply_tool_schemas = events.comply_tool_schemas
        except Exception:
            return None
    return _TAP


_COMPLY = None


def _comply_fn():
    """`comply_tool_schemas`, tap or no tap.

    The patch must land with FERRY_EVENTS off — that is the default — so this
    cannot go through the EventLog, which opens a file and starts a thread.
    It still PREFERS the tap's bound attribute when a tap exists, so the two
    ends of the feature stay one object to reach for (and to mock).
    """
    global _COMPLY
    tap = _tap() if tap_enabled() else None
    bound = getattr(tap, "comply_tool_schemas", None)
    if bound is not None:
        return bound
    if _COMPLY is None:
        try:
            _COMPLY = _events_module().comply_tool_schemas
        except Exception:
            return None
    return _COMPLY


def _public_lane_names(config_path: str) -> frozenset[str]:
    """Read the lane names a config marks `model_info: {public: true}`.

    Returns an empty set on any problem, which the middleware treats as
    "filter nothing" — see the fail-open note in the module docstring.
    """
    if not config_path or not os.path.exists(config_path):
        return frozenset()
    try:
        import yaml

        with open(config_path) as handle:
            cfg = yaml.safe_load(handle) or {}
        names = set()
        for entry in cfg.get("model_list") or []:
            if not isinstance(entry, dict):
                continue
            info = entry.get("model_info") or {}
            if isinstance(info, dict) and info.get("public") is True:
                name = entry.get("model_name")
                if isinstance(name, str) and name:
                    names.add(name)
        return frozenset(names)
    except Exception:
        return frozenset()


def filter_catalogue(payload: bytes, public: frozenset[str]) -> bytes | None:
    """Drop non-public entries from an OpenAI model-list body.

    Returns None when the body should be passed through unchanged: not JSON,
    not the shape we expect, nothing marked public, or filtering would empty a
    non-empty catalogue (which would look like a dead proxy to every client).
    """
    if not public:
        return None
    try:
        doc = json.loads(payload)
    except Exception:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
        return None

    kept = [
        item for item in doc["data"]
        if isinstance(item, dict) and item.get("id") in public
    ]
    if doc["data"] and not kept:
        # Every advertised name is unmarked: almost certainly a config that
        # predates the marker, not a deliberately empty catalogue.
        return None
    if len(kept) == len(doc["data"]):
        return None

    doc["data"] = kept
    return json.dumps(doc).encode()


# ── fleets ────────────────────────────────────────────────────────────────
# A fleet is a complete routing set — one deployment (plus its hops) per cloud
# lane — living in the SAME litellm.yaml as every other fleet, distinguished by
# a prefix on the model_name: `domestic.heavy`, `international.flash-or`. The
# set of fleets is DISCOVERED from those prefixes; there is no registry and no
# second file to drift. A client keeps sending the bare lane name and the
# resolver below rewrites it, so switching fleets needs no reload and no client
# restart.
#
# FAIL-OPEN, same doctrine as the catalogue filter: a config with no dotted
# names discovers no fleets, and with no fleets the resolver is a no-op that
# passes every model name through untouched.
CLOUD_LANES = ("heavy", "medium", "flash", "super-flash")
LOCAL_LANES = frozenset({"local-orch", "local-sub"})
LEGACY_HEAVY = frozenset({"orch", "orchestrator"})
# Bare aliases folded onto a cloud lane BEFORE fleet resolution. `orch` is the
# legacy driver name; `light`/`super-light` are the generic tier names a
# client may send instead of the flash lanes. Bare names only: a fleet-
# qualified alias (`domestic.light`) passes through untouched, exactly like
# `domestic.orch`. Aliases are NOT advertised in /v1/models (neither is
# `orch`). ferry_keys.LANE_ALIASES mirrors this map.
LANE_ALIASES = {"orch": "heavy", "orchestrator": "heavy",
                "light": "flash", "super-light": "super-flash"}
FLEET_HEADER = b"x-ferry-fleet"
CLIENT_HEADER = b"x-ferry-client"
FLEET_PATH = "/v1/ferry/fleet"
# Answered by the front itself (never litellm): what the local lanes offer a
# peer (context window, peer cap). See LaneCatalogueFilter._info.
INFO_PATH = "/v1/ferry/info"
KEYS_ENROLL_PATH = "/v1/ferry/keys/enroll"
KEYS_ENROLL_MAX_BODY = 64 * 1024
FLEET_STATE_ENV = "FERRY_FLEETS"
HOST_IDENTITY = "host"


def fleet_state_path(config_path: str) -> str:
    """Where the per-client selections live: beside litellm.yaml by default.

    FERRY_FLEETS overrides it, which is how the unit tests and a second host
    instance keep their state out of the real ~/.config/ferry."""
    override = (os.environ.get(FLEET_STATE_ENV) or "").strip()
    if override:
        return override
    return os.path.join(os.path.dirname(config_path or ""), "fleets.json")


def discover_fleets(config_path: str) -> dict:
    """{fleet: {lane: primary model string}} read out of the routing file.

    Every `model_name` containing a "." is split at the FIRST "." into
    (fleet, lane); the value is `litellm_params.model` of the FIRST deployment
    carrying that name, which is the primary by construction (the same rule
    _deployment_dict relies on). Names without a "." — the shared local GPU
    lanes — are ignored. Any read or parse problem returns {}: no fleets means
    the resolver is a no-op, which is the pre-fleets behaviour."""
    if not config_path or not os.path.exists(config_path):
        return {}
    try:
        import yaml

        with open(config_path) as handle:
            cfg = yaml.safe_load(handle) or {}
        out: dict = {}
        for entry in cfg.get("model_list") or []:
            if not isinstance(entry, dict):
                continue
            name = entry.get("model_name")
            if not isinstance(name, str) or "." not in name:
                continue
            fleet, lane = name.split(".", 1)
            if not fleet or not lane:
                continue
            params = entry.get("litellm_params") or {}
            model = params.get("model") if isinstance(params, dict) else ""
            lanes = out.setdefault(fleet, {})
            if lane not in lanes:
                lanes[lane] = model if isinstance(model, str) else ""
        return out
    except Exception:
        return {}


# Hosted (server-side) web search on a /v1/responses call that litellm serves
# through its Anthropic Messages handler. Codex sends `{"type": "web_search"}`
# in every request's tools; litellm translates it to Anthropic's
# `web_search_20250305` server tool, and the backend answers with a
# `server_tool_use` content block. Two failures follow, both in litellm's
# llms/anthropic/chat/handler.py ModelResponseIterator.chunk_parser (1.99):
#
#   1. Kimi's Anthropic-compatible endpoint (api.kimi.com/coding) runs a
#      pre-search on EVERY such request and streams
#      `{"type":"server_tool_use","name":"web_search"}` with NO `id`. The
#      parser reads content_block["id"] unconditionally (handler.py:913),
#      raises KeyError('id'), the streaming wrapper re-raises it as
#      MidStreamFallbackError, and the proxy's async_data_generator ends the
#      SSE stream with a bare `data: {"error": ...}` line — no
#      `response.completed`, so Codex retries 5x and exits with "stream
#      closed before response.completed". (Its web_search_tool_result is
#      empty, so the tool never bought anything on this backend.)
#   2. Even with an `id` (real Anthropic), the same
#      parser turns server_tool_use into an ordinary FUNCTION tool call named
#      `web_search`, which the Responses bridge hands back to the client as a
#      function_call it has no handler for.
#
# So the hosted search tool is dropped from a /v1/responses request whose
# resolved lane — or any fallback hop of it — is served in the Messages
# dialect. Responses-native backends (chatgpt/responses/*) keep it: there the
# tool is executed upstream and round-trips correctly.
RESPONSES_PATHS = frozenset({"/v1/responses", "/responses"})
MESSAGES_DIALECT_PREFIXES = ("anthropic/",)
HOSTED_SEARCH_RULE = "hosted_search_unsupported_on_messages_backend"


def messages_dialect_lanes(config_path: str) -> frozenset:
    """Every model_name that is, or falls back to, a Messages-dialect deployment.

    A name qualifies when ANY deployment carrying it has a `litellm_params.model`
    with a MESSAGES_DIALECT_PREFIXES prefix, or when any name in its
    `router_settings.fallbacks` entry does — the front cannot know which hop
    litellm will pick, and a mid-stream fallback onto the Messages hop fails
    exactly like a primary would. Any read or parse problem returns an empty
    set, which leaves every request untouched (the pre-fix behaviour)."""
    if not config_path or not os.path.exists(config_path):
        return frozenset()
    try:
        import yaml

        with open(config_path) as handle:
            cfg = yaml.safe_load(handle) or {}
        direct = set()
        for entry in cfg.get("model_list") or []:
            if not isinstance(entry, dict):
                continue
            name = entry.get("model_name")
            params = entry.get("litellm_params")
            model = params.get("model") if isinstance(params, dict) else None
            if (isinstance(name, str) and isinstance(model, str)
                    and model.startswith(MESSAGES_DIALECT_PREFIXES)):
                direct.add(name)
        out = set(direct)
        router = cfg.get("router_settings") or {}
        chains = router.get("fallbacks") if isinstance(router, dict) else None
        for chain in chains if isinstance(chains, list) else []:
            if not isinstance(chain, dict):
                continue
            for name, hops in chain.items():
                if isinstance(hops, list) and any(h in direct for h in hops):
                    out.add(name)
        return frozenset(out)
    except Exception:
        return frozenset()


def strip_hosted_search(doc) -> list:
    """Drop hosted web-search tools from a Responses body, IN PLACE.

    Returns one schema_warnings-shaped finding per dropped tool (`fixed: True`)
    and leaves `doc` untouched when there is nothing to drop. A body whose
    tools are ALL dropped loses `tools` and `tool_choice` too, since a
    tool_choice with no tools is a 400 on most backends. Never raises."""
    found = []
    try:
        tools = doc.get("tools") if isinstance(doc, dict) else None
        if not isinstance(tools, list):
            return found
        kept = []
        for tool in tools:
            kind = tool.get("type") if isinstance(tool, dict) else None
            if isinstance(kind, str) and kind.startswith("web_search"):
                found.append({"tool": kind, "path": "(root)",
                              "rule": HOSTED_SEARCH_RULE, "fixed": True})
            else:
                kept.append(tool)
        if found:
            if kept:
                doc["tools"] = kept
                choice = doc.get("tool_choice")
                if (isinstance(choice, dict) and isinstance(choice.get("type"), str)
                        and choice["type"].startswith("web_search")):
                    doc["tool_choice"] = "auto"   # it forced the dropped tool
            else:
                doc.pop("tools", None)
                doc.pop("tool_choice", None)
                doc.pop("parallel_tool_calls", None)
    except Exception:
        return []
    return found


# Codex CLI 0.159 (multi-agent) hands a subagent its task as an `agent_message`
# input item on POST /v1/responses. The header rides in an `input_text` part,
# but the PAYLOAD is PLAINTEXT sitting in a part typed `encrypted_content`:
#   {"type":"encrypted_content","encrypted_content":"Reply with exactly: ..."}
# litellm routes OpenRouter deployments natively to OpenRouter's /v1/responses
# (OpenRouterResponsesAPIConfig), and OpenRouter silently DROPS that part. The
# subagent then sees an empty "Payload:", wanders the filesystem, and the
# parent waits forever. Retyping the part as `input_text` fixes it (A/B on the
# identical capture, 4 runs each: verbatim 0/4 answered, retyped 4/4). The
# rewrite is NOT lane-scoped: plaintext in an input_text part is correct for
# every backend, and a lane check would only add a way to miss. It IS
# path-scoped (RESPONSES_PATHS, at the call site) because `agent_message` is a
# Responses-API item type and chat bodies must stay byte-identical.
# `reasoning` items also carry `encrypted_content`, but those are real opaque
# blobs and are never touched: only `agent_message` content parts are retyped.
def rewrite_agent_message_payload(doc) -> bool:
    """Retype plaintext `encrypted_content` parts of `agent_message` input items.

    Mutates `doc["input"]` only by REPLACING it with a rebuilt list; the
    original item and part objects are copied, never edited. Returns True only
    when something was rewritten. Never raises: on any failure `doc` is left
    exactly as it was and the caller forwards the original bytes."""
    try:
        items = doc.get("input") if isinstance(doc, dict) else None
        if not isinstance(items, list):
            return False
        rebuilt = []
        changed = False
        for item in items:
            parts = item.get("content") if (
                isinstance(item, dict) and item.get("type") == "agent_message"
            ) else None
            if isinstance(parts, list):
                new_parts = []
                touched = False
                for part in parts:
                    if (isinstance(part, dict)
                            and part.get("type") == "encrypted_content"
                            and isinstance(part.get("encrypted_content"), str)):
                        new_parts.append({"type": "input_text",
                                          "text": part["encrypted_content"]})
                        touched = True
                    else:
                        new_parts.append(part)
                if touched:
                    item = dict(item)
                    item["content"] = new_parts
                    changed = True
            rebuilt.append(item)
        if changed:
            doc["input"] = rebuilt
        return changed
    except Exception:
        return False


def fleet_gaps(fleets: dict) -> list:
    """Human-readable complaints about fleets missing a cloud lane.

    Logged to stderr at startup rather than raised: a typo in one lane of one
    fleet degrades that lane (its requests 400 with the same message) instead
    of taking the whole front door down."""
    out = []
    for fleet, lanes in (fleets or {}).items():
        for lane in CLOUD_LANES:
            if lane not in (lanes or {}):
                out.append("fleet %r has no lane %r" % (fleet, lane))
    return out


class FleetStateError(Exception):
    """The selection file exists and cannot be understood.

    Loud on purpose: falling through to the default would silently move every
    client's lane set, which is exactly the surprise this feature must not
    produce."""


class FleetState:
    """The per-client fleet selections, read from and written to one file.

    The front door runs four uvicorn workers, so process memory cannot be the
    truth. Each instance caches the parsed document and the file's
    st_mtime_ns, and re-reads whenever that moves — one os.stat per request,
    which is cheaper than the json parse it usually avoids.

    A MISSING file is not an error: it means "nobody has chosen anything yet",
    whose default is the first fleet in discovery order (which is file order,
    dicts having kept insertion order since 3.7). It is written on the first
    mutation.
    """

    def __init__(self, path: str, fleets: dict) -> None:
        self.path = path
        self.fleets = fleets or {}
        self._doc = None
        self._mtime = None

    def _first_fleet(self) -> str:
        for name in self.fleets:
            return name
        return ""

    def _empty(self) -> dict:
        return {"default": self._first_fleet(), "clients": {}}

    def load(self) -> dict:
        try:
            mtime = os.stat(self.path).st_mtime_ns
        except FileNotFoundError:
            self._doc = self._empty()
            self._mtime = None
            return self._doc
        except OSError as exc:
            raise FleetStateError("%s: %s" % (self.path, exc))
        if self._doc is not None and self._mtime == mtime:
            return self._doc
        try:
            with open(self.path) as handle:
                doc = json.load(handle)
        except Exception as exc:
            raise FleetStateError("%s: %s" % (self.path, exc))
        if not isinstance(doc, dict):
            raise FleetStateError("%s: not a JSON object" % (self.path,))
        default = doc.get("default")
        clients = doc.get("clients")
        self._doc = {
            "default": default if isinstance(default, str) and default
            else self._first_fleet(),
            "clients": {k: v for k, v in (clients or {}).items()
                        if isinstance(k, str) and isinstance(v, str)}
            if isinstance(clients, dict) else {},
        }
        self._mtime = mtime
        return self._doc

    def default(self) -> str:
        return self.load()["default"]

    def selection_for(self, identity: str):
        return self.load()["clients"].get(identity)

    def _write(self, doc: dict) -> dict:
        """tmp + os.replace, so a concurrent worker never reads a half file.

        The tmp name is UNIQUE PER WRITER, not `path + ".tmp"`: with four
        workers, a shared name lets writer B truncate A's already-fsynced tmp
        before A's os.replace, so A would rename B's bytes into place while A's
        cache still held A's document."""
        directory = os.path.dirname(self.path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        # Same directory as the target, so os.replace stays same-filesystem.
        fd, tmp = tempfile.mkstemp(dir=directory or ".",
                                   prefix=os.path.basename(self.path) + ".")
        try:
            with os.fdopen(fd, "w") as handle:
                json.dump(doc, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, self.path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        # Between os.replace and a stat, ANOTHER worker's os.replace can land.
        # Caching our own doc under that writer's mtime would make load() see
        # an unchanged mtime and serve the wrong selection until the next
        # write. So never trust the mtime observed after our own write: drop
        # the cache and let the next load() re-read.
        self._doc = None
        self._mtime = None
        return doc

    def set_selection(self, identity: str, fleet) -> dict:
        doc = dict(self.load())
        clients = dict(doc["clients"])
        if fleet is None:
            clients.pop(identity, None)
        else:
            clients[identity] = fleet
        doc["clients"] = clients
        return self._write(doc)

    def set_default(self, fleet: str) -> dict:
        doc = dict(self.load())
        doc["clients"] = dict(doc["clients"])
        doc["default"] = fleet
        return self._write(doc)

    def document(self, identity: str) -> dict:
        doc = self.load()
        return {
            "you": identity,
            "fleet": doc["clients"].get(identity) or doc["default"],
            "default": doc["default"],
            "fleets": self.fleets,
            "clients": dict(doc["clients"]),
        }


class ResolveError(Exception):
    """A fleet or lane named by a request does not exist.

    Answered as HTTP 400 with the message verbatim. Nothing ever falls through
    to the default on a bad name: silently serving a different lineup than the
    one asked for is the one failure mode this feature must not have."""


def _header_text(headers: dict, name: bytes) -> str:
    value = (headers or {}).get(name)
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8", "replace")
        except Exception:
            return ""
    return value.strip() if isinstance(value, str) else ""


def caller_identity(scope, headers: dict) -> str:
    """Who is asking: X-Ferry-Client > 'host' on loopback > the peer IP.

    A headerless client reaching the host through `tailscale serve` arrives
    from loopback and is therefore 'host'. That is documented, not worked
    around: regenerated client configs carry the header. A valid device key
    outranks all three: the key's name is the identity."""
    # A device key IS the identity: it outranks X-Ferry-Client, so a device
    # cannot read or move another client's sticky fleet by claiming its name.
    if (scope or {}).get(KEY_ENTRY_SCOPE):
        return str(scope.get(KEY_SCOPE) or "")
    named = _header_text(headers, CLIENT_HEADER)
    if named:
        return named
    scope = scope or {}
    if _is_loopback_client(scope):
        return HOST_IDENTITY
    client = scope.get("client")
    return str(client[0]) if client else ""


# ── the client lock ──────────────────────────────────────────────────────────
# Only the host may leave the domestic fleet; every other caller is pinned to
# it. LOCK_FLEET (defined after _front_sibling) is a guard-restricted fleet.
# Headers a reverse proxy (tailscale serve, nginx, ...) adds. A request from
# loopback carrying any of them was relayed, so its peer address says nothing.
_PROXY_HEADERS = frozenset({b"x-forwarded-for", b"forwarded", b"x-real-ip"})


class FleetLockError(ResolveError):
    """A non-host caller asked for a fleet other than the lock fleet.

    Answered as HTTP 403 (a plain ResolveError is a 400)."""


def lock_message(fleet) -> str:
    return ("this ferry host locks clients to the %s fleet; %r is host-only"
            % (LOCK_FLEET, fleet))


def is_host_caller(scope, headers: dict) -> bool:
    """Strict: whether this request is provably the host itself.

    Distinct from caller_identity (sticky-selection bookkeeping, which counts a
    headerless tailscale-served client as 'host'). All must hold: no device
    key, a loopback peer, no proxy/tailscale header, and an X-Ferry-Client
    that is absent or 'host'."""
    scope = scope or {}
    headers = headers or {}
    if scope.get(KEY_ENTRY_SCOPE):
        return False
    if not _is_loopback_client(scope):
        return False
    for name in headers:
        if name in _PROXY_HEADERS or name.startswith(b"tailscale-"):
            return False
    named = _header_text(headers, CLIENT_HEADER)
    return not named or named == HOST_IDENTITY


def resolve_model(model: str, header_fleet: str, identity: str,
                  state: "FleetState", locked: bool = False) -> str:
    """The bare lane name a client sent, rewritten to a real fleet lane.

    Precedence, first match wins (spec §4): an explicit fleet prefix, a local
    lane, the X-Ferry-Fleet header, the caller's sticky selection, the
    host-wide default. `orch`/`orchestrator` fold into `heavy` and `light`/`super-light`
    into `flash`/`super-flash` first (LANE_ALIASES).
    Anything that is not a cloud lane after that fold passes through untouched
    so litellm answers it exactly as it does today.

    `locked` (a non-host caller): an explicit qualified name or the header
    naming a fleet other than LOCK_FLEET raises FleetLockError, and a bare
    lane ignores the sticky selection and the default and means LOCK_FLEET."""
    if not isinstance(model, str) or not model:
        return model
    fleets = state.fleets
    if not fleets:
        # Fail-open: a config with no dotted names discovers no fleets, and
        # with no fleets there is nothing to resolve to. Without this, the
        # default falls back to the empty string and every cloud lane 400s.
        return model
    if locked:
        asked = (header_fleet or "").strip()
        if asked and asked != LOCK_FLEET:
            raise FleetLockError(lock_message(asked))
    if "." in model and model.split(".", 1)[0] in fleets:
        if locked and model.split(".", 1)[0] != LOCK_FLEET:
            raise FleetLockError(lock_message(model.split(".", 1)[0]))
        return model
    if model in LOCAL_LANES:
        return model
    lane = LANE_ALIASES.get(model, model)
    if lane not in CLOUD_LANES:
        return model
    fleet = (header_fleet or "").strip()
    if locked:
        fleet = LOCK_FLEET
    if not fleet:
        try:
            fleet = state.selection_for(identity) or state.default()
        except FleetStateError as err:
            # The file was readable at startup (build_app checked), so a
            # failure HERE is a mid-run corruption. The first discovered fleet
            # is exactly what a MISSING file means, so serving it is
            # deterministic rather than a silent bare-lane passthrough into a
            # litellm model-not-found; the rate-limited warn keeps it loud.
            _fleet_warn(err, action="fell back to the first fleet")
            fleet = state._first_fleet()
    if fleet not in fleets:
        raise ResolveError("unknown fleet %r; fleets: %s"
                           % (fleet, ", ".join(fleets)))
    if lane not in fleets[fleet]:
        raise ResolveError("fleet %r has no lane %r" % (fleet, lane))
    return "%s.%s" % (fleet, lane)


def rewrite_body_model(body: bytes, model: str) -> bytes:
    """The request body with its top-level `model` replaced.

    Compact separators because the body is regenerated anyway and every byte
    is re-sent upstream; the ASGI content-length is recomputed by the caller
    from what this returns.

    Caller contract: only call this when the body is a JSON OBJECT carrying a
    top-level string `model`, and wrap the call in `except Exception` — a
    non-JSON body raises, and an object without a `model` key silently GAINS
    one rather than being left alone."""
    doc = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
    doc["model"] = model
    return json.dumps(doc, separators=(",", ":")).encode()


def mark_domestic_only(doc: dict) -> None:
    """Stamp `metadata.ferry_domestic_only = true` on a non-host request body.

    The per-deployment hook reads it to refuse Chinese deployments reached
    through non-fleet names. Existing metadata keys survive; a non-dict
    `metadata` is replaced (the marker is a security control, not optional)."""
    meta = doc.get("metadata")
    if not isinstance(meta, dict):
        meta = {}
    meta["ferry_domestic_only"] = True
    doc["metadata"] = meta


def synthesize_catalogue(payload: bytes, public: frozenset, fleets: dict,
                         fleet: str) -> "bytes | None":
    """filter_catalogue, plus a bare entry per public cloud lane of `fleet`.

    A client on `international` lists heavy/medium/flash/super-flash (its own, bare)
    alongside every public fleet lane, so `ferry opencode`'s catalogue check,
    `ferry status` and host-reset's verifier keep matching bare names while a
    curious client can still see and pin a specific fleet lane.

    `fleets` is RESERVED and intentionally unused: what gets a bare entry is
    `public` ∩ CLOUD_LANES ∩ upstream-advertised, and since discovery and the
    upstream catalogue both derive from the same `model_list` they cannot
    diverge. Do not gate on it.

    Same fail-open contract as filter_catalogue: None means "send the upstream
    bytes untouched"."""
    if not public:
        return None
    try:
        doc = json.loads(payload)
    except Exception:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("data"), list):
        return None
    kept = [item for item in doc["data"]
            if isinstance(item, dict) and item.get("id") in public]
    if doc["data"] and not kept:
        return None
    bare = []
    by_id = {item["id"]: item for item in kept}
    for lane in CLOUD_LANES:
        name = "%s.%s" % (fleet, lane)
        if name in public and name in by_id:
            entry = dict(by_id[name])
            entry["id"] = lane
            bare.append(entry)
    if not bare and len(kept) == len(doc["data"]):
        return None
    doc["data"] = bare + kept
    return json.dumps(doc).encode()


def _bearer_ok(headers: dict) -> bool:
    """Whether a control-plane request carries the configured master key.

    No key configured means no check — the same posture litellm itself takes,
    and the host's own loopback tooling relies on it."""
    key = (os.environ.get("LITELLM_MASTER_KEY") or "").strip()
    if not key:
        return True
    auth = _header_text(headers, b"authorization")
    parts = auth.split(None, 1)
    return len(parts) == 2 and parts[0].lower() == "bearer" and parts[1] == key


# ── per-device client keys ───────────────────────────────────────────────────
# A client may present `fk-<name>-<random>` instead of the master key. The
# front door checks it against ~/.config/ferry/keys.json (front/ferry_keys.py),
# then REWRITES the credential to the master before litellm sees the request,
# so litellm's own auth is unchanged. The master key keeps working untouched.
# Only an `fk-` credential ever reads the key store: master and bare requests
# stay one header compare. Fail-closed: a corrupt store refuses fk- keys (and
# says so on stderr, rate-limited); it never lets them through.
KEY_PREFIX = "fk-"
KEY_SCOPE = "ferry.key"
KEY_ENTRY_SCOPE = "ferry.key_entry"
KEY_WARN_INTERVAL = 60.0
_KEY_CACHE = None
_KEY_WARNED: dict = {}
_KEY_REASONS = {
    "unknown": "unknown ferry device key",
    "revoked": "this ferry device key has been revoked",
    "expired": "this ferry device key has expired",
}
ANTHROPIC_PATHS = ("/v1/messages", "/messages")
# A valid device key is swapped for the master, so it may only reach the
# routes a client actually calls — never litellm's admin surface (/key/*,
# /config/*, /model/new, …) at master power. Every rule is a (method, WHOLE
# path) pair: litellm 1.99.0 also has routes whose FIRST segment is a param
# (/{provider}/v1/files*, /{provider}/v1/batches*,
# /{mcp_server_name}/{mcp,token,register,authorize}), so any prefix rule — or
# any bare two-segment form like /models/<x> or /responses/<x> — lands a
# client-looking path on a file, batch or MCP OAuth handler. Where the bare
# form collides that way, only the /v1 (/v1beta) form is admitted.
# lib/ferry-front-routes.test.py proves this against litellm's real, complete
# route table; update both together.
#
# A route is also admitted only if the front can LIMIT and METER it there:
# lane check (incl. fleet resolution), RPM, monthly token budget, token
# accounting and events. Gemini-native generate (POST
# /v1beta/models/<lane>:generateContent and :streamGenerateContent,
# GEMINI_GENERATE_RE) meets that: it is an is_inference_path, _fleet_rewrite
# reads the lane from the PATH (litellm serves the path model, not a body
# `model`), resolves it to `<fleet>.<lane>` and rewrites the path, _key_admit
# runs before upstream, and the Gemini collector (_gemini_metrics_class)
# charges `usageMetadata` from the JSON or SSE body. countTokens, every other
# /v1beta route and the bare /models/<x>:… forms are not metered and stay
# refused, as do websockets (realtime, the responses socket), which never
# reach _key_admit. The master still reaches all of them.
KEY_ROUTE_REFUSED = "device keys may not call this route"
WEBSOCKET_METHOD = "WEBSOCKET"   # the method slot for a websocket upgrade
DEVICE_KEY_EXACT_ROUTES = {
    "GET": frozenset({"/v1/models", "/models",
                      "/health/liveliness", "/health/liveness",  # ferry-dash probe
                      FLEET_PATH, INFO_PATH}),
    "POST": frozenset({"/v1/chat/completions", "/chat/completions",
                       "/v1/completions", "/completions",
                       "/v1/embeddings", "/embeddings",
                       "/v1/messages", "/v1/messages/count_tokens",
                       "/v1/responses", "/responses", "/v1/responses/compact",
                       FLEET_PATH}),
    WEBSOCKET_METHOD: frozenset(),   # no websocket is metered yet
}
# Stored responses (GET/DELETE /v1/responses/<id>, its input_items and
# cancel) are NOT client routes: no ferry client polls them, and a GET would
# re-meter the stored response's usage on every poll. Only creating a
# response (POST /v1/responses, and its /compact) is admitted.
_SEGMENT = r"[^/]+"
DEVICE_KEY_PATTERN_ROUTES = {
    "GET": (re.compile(r"/v1/models/" + _SEGMENT),),
    "POST": (GEMINI_GENERATE_RE,),
}


def device_key_route_allowed(method: str, path: str) -> bool:
    """Whether a valid device key may call (method, path); every rule is
    anchored to the whole path. `method` is WEBSOCKET_METHOD for an upgrade."""
    if not path or not method:
        return False
    if path in DEVICE_KEY_EXACT_ROUTES.get(method, ()):
        return True
    return any(rx.fullmatch(path) for rx in DEVICE_KEY_PATTERN_ROUTES.get(method, ()))


_OPENAI_ERRORS = {401: ("invalid_request_error", "invalid_api_key"),
                  403: ("invalid_request_error", "model_not_allowed"),
                  429: ("requests", "rate_limit_exceeded"),
                  503: ("server_error", "key_store_unavailable")}
_ANTHROPIC_ERRORS = {401: "authentication_error", 403: "permission_error",
                     429: "rate_limit_error", 503: "api_error"}


def _front_sibling(name: str):
    """Import front/<name>.py whether or not front/ is on sys.path.

    Shares the sys.modules entry, so a test that did `import ferry_keys`
    and this loader hand out the same module (and the same exception
    classes)."""
    if name in sys.modules:
        return sys.modules[name]
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(name, None)
        raise
    return module


def _keys_module():
    return _front_sibling("ferry_keys")


# The one fleet a non-host caller may use: the guard's restricted (US-only) one.
LOCK_FLEET = "domestic"
assert LOCK_FLEET in _front_sibling("ferry_fleet_guard").RESTRICTED_FLEETS, \
    "LOCK_FLEET must be a guard-restricted fleet"


def _key_cache():
    global _KEY_CACHE
    if _KEY_CACHE is None:
        _KEY_CACHE = _keys_module().KeyCache()
    return _KEY_CACHE


def _key_warn(err, stream=None, clock=None) -> bool:
    """One stderr line per distinct key-store error per KEY_WARN_INTERVAL."""
    try:
        key = (type(err).__name__, str(err))
        now = (clock or time.monotonic)()
        last = _KEY_WARNED.get(key)
        if last is not None and now - last < KEY_WARN_INTERVAL:
            return False
        _KEY_WARNED[key] = now
        print("ferry-front: client keys: %s: %s" % key, file=stream or sys.stderr)
        return True
    except Exception:
        return False


def _master_key() -> str:
    return (os.environ.get("LITELLM_MASTER_KEY") or "").strip()


# Every header litellm 1.99 reads a client key from, in its precedence order:
# litellm/proxy/auth/user_api_key_auth.py `get_api_key` checks
# x-litellm-api-key (Bearer/Basic stripped), Authorization, API-Key,
# x-api-key, x-goog-api-key, Ocp-Apim-Subscription-Key, then `?key=` on
# generateContent routes only. QUERY_KEY handles that last, non-header source.
CREDENTIAL_HEADERS = (b"x-litellm-api-key", b"authorization", b"api-key",
                      b"x-api-key", b"x-goog-api-key", b"ocp-apim-subscription-key")
# Where an admitted `?key=` device key's master goes: litellm reads this
# header first on every route, and a header, unlike the query string, is
# never printed by uvicorn's access log.
MASTER_KEY_HEADER = b"x-litellm-api-key"
QUERY_KEY = "key"
_KEY_AMBIGUOUS = ("ambiguous credentials: send exactly one credential, and when "
                  "it is a ferry device key, send only that key")


def _unquote(text) -> str:
    """Strip whitespace and any matching surrounding quotes."""
    text = (text or "").strip()
    while len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    return text


def _is_device_key(token) -> bool:
    """`fk-…`, case-insensitively (tokens are minted lower-case base32)."""
    return (isinstance(token, str)
            and token[:len(KEY_PREFIX)].lower() == KEY_PREFIX)


def _header_token(name: bytes, text: str):
    """The credential one header carries, or None.

    Authorization: `Bearer <token>`, or a scheme-less `fk-…` (a device key
    pasted without its scheme is still a presented device key). Every other
    credential header: the whole value. Surrounding quotes are stripped."""
    text = _unquote(text)
    if name == MASTER_KEY_HEADER:
        # litellm strips a "Bearer " scheme from this header, so do we.
        parts = text.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return _unquote(parts[1]) or None
        return text or None
    if name != b"authorization":
        return text or None
    parts = text.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return _unquote(parts[1]) or None
    if len(parts) == 1 and _is_device_key(_unquote(parts[0])):
        return _unquote(parts[0])
    return None


def _carries_device_key(text: str) -> bool:
    """Whether a raw credential value mentions an fk- key anywhere as a word
    (after a scheme, a comma, inside quotes, in any case), not merely as a
    substring of some other token."""
    for sep in (",", ";", "="):
        text = text.replace(sep, " ")
    return any(_is_device_key(_unquote(word)) for word in text.split())


def _canonical(token):
    """A device key compares and hashes lower-case; anything else as sent."""
    return token.lower() if _is_device_key(token) else token


def presented_credential(headers: dict):
    """(header name, credential) — the first CREDENTIAL_HEADERS entry set."""
    for name in CREDENTIAL_HEADERS:
        token = _header_token(name, _header_text(headers, name))
        if token:
            return name, token
    return None, None


def _query_parts(scope) -> list:
    raw = scope.get("query_string") or b""
    if isinstance(raw, str):
        raw = raw.encode("latin-1", "replace")
    return bytes(raw).split(b"&") if raw else []


def _is_query_key(part: bytes) -> bool:
    name = part.partition(b"=")[0].decode("latin-1")
    return urllib.parse.unquote_plus(name) == QUERY_KEY


def _query_keys(parts) -> list:
    """Every `?key=` value, URL-decoded, in order."""
    return [urllib.parse.unquote_plus(p.partition(b"=")[2].decode("utf-8", "replace"))
            for p in parts if _is_query_key(p)]


def _strip_query_key(scope, parts) -> None:
    """Remove every `key=` parameter; the rest of the query string is kept
    byte for byte.

    Never REWRITE it to the master: this middleware is the outermost app, so
    `scope` is uvicorn's own, and its access log prints this query string
    (into ~/.config/ferry/litellm.log); litellm also stores the request URL
    in its metadata. The master travels in MASTER_KEY_HEADER instead."""
    scope["query_string"] = b"&".join(p for p in parts if not _is_query_key(p))


def _credential_headers(scope):
    """[(lowercased name, text)] of every credential header, in order."""
    out = []
    for key, value in scope.get("headers") or []:
        name = bytes(key).lower()
        if name in CREDENTIAL_HEADERS:
            out.append((name, bytes(value).decode("utf-8", "replace").strip()))
    return out


def _replace_credential(scope, master: str) -> None:
    """Swap every non-empty credential header for the master (or drop it);
    empty ones are dropped.

    Only called once authenticate() has proven every non-empty credential
    header carries the validated key, so no other credential survives."""
    out = []
    for key, value in scope.get("headers") or []:
        name = bytes(key).lower()
        if name in CREDENTIAL_HEADERS:
            if master and _unquote(bytes(value).decode("utf-8", "replace")):
                out.append((name, b"Bearer " + master.encode()
                            if name == b"authorization" else master.encode()))
            continue
        out.append((key, value))
    scope["headers"] = out


def authenticate(scope):
    """Admit or refuse this request's credential. None = proceed.

    Sets scope["ferry.key"] to "master", "" (no or foreign credential) or the
    device key's name; a valid device key also gets scope["ferry.key_entry"]
    and has its credential rewritten. A refusal is (status, message).

    The sources are every CREDENTIAL_HEADERS header plus `?key=`. Ambiguity
    is refused before any lookup whenever an fk- word appears in any of
    them: a repeated credential header, or any different non-empty
    credential beside the device key, would let the front door validate one
    value while litellm reads another. Empty credential headers are ignored.
    Without an fk- word the request keeps today's behaviour exactly
    (duplicates included), and master and bare requests never reach the key
    store."""
    scope[KEY_SCOPE] = ""
    creds = _credential_headers(scope)
    parts = _query_parts(scope)
    qkeys = _query_keys(parts) if parts else []
    fk_query = any(_carries_device_key(v) for v in qkeys)
    if not creds and not fk_query:
        return None
    master = _master_key()
    if not fk_query and not any(_carries_device_key(t) for _, t in creds):
        _, value = presented_credential(dict(creds))
        if (value is not None and master
                and hmac.compare_digest(value.encode(), master.encode())):
            scope[KEY_SCOPE] = "master"
        return None
    if fk_query:
        # Admitted or refused, a device key never stays in the query string
        # uvicorn logs.
        _strip_query_key(scope, parts)
    present = [(n, t) for n, t in creds if _unquote(t)]
    names = [n for n, _ in present]
    qvalues = [_unquote(v) for v in qkeys if _unquote(v)]
    if len(names) != len(set(names)) or len(qvalues) > 1:
        return 401, _KEY_AMBIGUOUS
    tokens = [_canonical(_header_token(n, t)) for n, t in present]
    tokens += [_canonical(v) for v in qvalues]
    value = tokens[0] if tokens else None
    if not _is_device_key(value) or any(t != value for t in tokens):
        return 401, _KEY_AMBIGUOUS
    try:
        entry, reason = _key_cache().lookup(value)
    except Exception as err:
        _key_warn(err)
        return 401, ("the ferry key store is unreadable, so device keys are "
                     "refused until it is fixed (see the host's front log)")
    if entry is None:
        return 401, _KEY_REASONS.get(reason, _KEY_REASONS["unknown"])
    method = (WEBSOCKET_METHOD if scope.get("type") == "websocket"
              else scope.get("method", ""))
    if not device_key_route_allowed(method, scope.get("path", "")):
        # A real key on the wrong route: 403, and nothing is rewritten.
        return 403, KEY_ROUTE_REFUSED
    # A private copy: downstream steps may not mutate the cache's entry.
    entry = dict(entry, lanes=list(entry["lanes"])
                 if isinstance(entry.get("lanes"), list) else entry.get("lanes"))
    scope[KEY_SCOPE] = entry["name"]
    scope[KEY_ENTRY_SCOPE] = entry
    _replace_credential(scope, master)
    if qkeys:
        _strip_query_key(scope, parts)
        if master and not any(bytes(k).lower() == MASTER_KEY_HEADER
                              for k, _ in scope["headers"]):
            scope["headers"].append((MASTER_KEY_HEADER, master.encode()))
    return None


def is_anthropic_path(path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in ANTHROPIC_PATHS)


def key_error_body(path, status, message, code=None, openai_type=None) -> dict:
    """An error body the calling SDK can parse: Anthropic shape on /v1/messages,
    OpenAI shape everywhere else."""
    if is_anthropic_path(path or ""):
        return {"type": "error", "error": {
            "type": _ANTHROPIC_ERRORS.get(status, "api_error"), "message": message}}
    otype, ocode = _OPENAI_ERRORS.get(status, ("server_error", None))
    return {"error": {"message": message, "type": openai_type or otype,
                      "param": None, "code": code or ocode}}


# ── device-key limits and token accounting ──────────────────────────────────
# A device key's lanes, RPM and monthly token budget are checked AFTER fleet
# resolution (a lane limit must see both the requested and the resolved
# `<fleet>.<lane>`), and only a request that passed is charged. Tokens are
# input + output: reasoning is already inside output (lib/ferry_metrics.py).
# Tokens are added on completion, so every request already in flight when a
# budget is crossed has passed admission: requests already in flight can
# overshoot the budget, bounded by the key's concurrency, not by one request.
# The SQLite calls (5 s busy timeout) run in a worker thread so a stuck writer
# never stalls the event loop. Master and bare requests never touch any of it.
KEY_ADMITTED_SCOPE = "ferry.key_admitted"
_USAGES: dict = {}


def _usage_module():
    return _front_sibling("ferry_keys_usage")


def _usage():
    """One Usage per DB path per process; the path is read per call."""
    mod = _usage_module()
    path = mod.usage_path()
    usage = _USAGES.get(path)
    if usage is None:
        usage = _USAGES[path] = mod.Usage(path)
    return usage


def _usage_forget(usage) -> None:
    """Drop a cached Usage after it failed, so the next request builds a fresh
    one. A cached instance skips schema creation, so a DB file deleted while
    the front runs would otherwise fail ("no such table") until a restart."""
    for path, cached in list(_USAGES.items()):
        if cached is usage:
            _USAGES.pop(path, None)


def _usage_admit(name, rpm, budget_tokens):
    """Usage.admit on the current DB; a failed instance is forgotten. Raises."""
    usage = _usage()
    try:
        return usage.admit(name, rpm, budget_tokens)
    except Exception:
        _usage_forget(usage)
        raise


def _account_tokens(scope, observed) -> None:
    """Charge an admitted device-key request its tokens. Never raises.

    input + output only: reasoning tokens are already inside output
    (lib/ferry_metrics.py). A refused request was never admitted, so its
    error body costs nothing. Synchronous: callers run it off the event loop
    (_charge_tokens)."""
    try:
        if not scope.get(KEY_ADMITTED_SCOPE):
            return
        tokens = 0
        for field in ("input_tokens", "output_tokens"):
            value = (observed or {}).get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                tokens += int(value)
        if tokens:
            usage = _usage()
            try:
                usage.add_tokens(scope[KEY_SCOPE], tokens)
            except Exception:
                _usage_forget(usage)
                raise
    except Exception as err:
        _key_warn(err)


async def _charge_tokens(scope, observed) -> None:
    """_account_tokens in a worker thread; a no-op (no thread hop) for a
    request that was never admitted. Never raises anything but a cancel.

    Called ONLY from _inference's `finally`, never from inside the send
    chain: behind uvicorn (ASGI spec 2.3) Starlette's StreamingResponse
    cancels the task streaming the body as soon as the final body is sent,
    and an executor job cancelled before a worker picks it up is dropped.
    The job is submitted synchronously (before the first await) and awaited
    through asyncio.shield, so cancelling this coroutine, or the whole
    request task, never cancels the charge itself."""
    try:
        if observed is None or not scope.get(KEY_ADMITTED_SCOPE):
            return
        job = asyncio.get_running_loop().run_in_executor(
            None, _account_tokens, scope, observed)
        await asyncio.shield(job)
    except Exception as err:
        _key_warn(err)


# ── keyed LAN peers (issue #16) ─────────────────────────────────────────────
# ~/.config/ferry/lan.json (FERRY_LAN_FILE), when present, switches the front
# from "any peer may call bare" to "keyed": every caller that is not provably
# loopback must come from an `allow` address AND present a valid device key,
# whose own `sources` (if set) narrow the addresses further. Absent file =
# policy off, today's behaviour byte for byte: one stat per request, cached
# on (mtime, size, inode) like KeyCache. A file that exists but cannot be
# read or validated fails CLOSED for non-loopback callers only.
LAN_FILE_ENV = "FERRY_LAN_FILE"
LAN_DEFAULT_LOCAL_INFLIGHT = 2
LAN_WARN_INTERVAL = 60.0
LAN_PEER_REFUSED = "peer_not_allowed"
LAN_KEY_REQUIRED = "device_key_required"
LAN_POLICY_UNREADABLE = "lan_policy_unreadable"
INFLIGHT_SCOPE = "ferry.inflight"
INFLIGHT_JOB_SCOPE = "ferry.inflight_job"
LAN_POLICY_SCOPE = "ferry.lan_policy"   # set only for a non-loopback caller
_LAN_CACHE = None
_LAN_WARNED: dict = {}


class LanPolicyError(Exception):
    """lan.json exists but is unreadable or invalid; peers are refused."""


class LanPolicy:
    __slots__ = ("allow", "peer_local_inflight")

    def __init__(self, allow, peer_local_inflight) -> None:
        self.allow = tuple(allow)
        self.peer_local_inflight = peer_local_inflight


def lan_path(env=None) -> str:
    env = os.environ if env is None else env
    return env.get(LAN_FILE_ENV) or os.path.join(
        os.path.expanduser("~"), ".config", "ferry", "lan.json")


def parse_lan_policy(doc, path) -> LanPolicy:
    """{"peers": "keyed", "allow": [IP or CIDR, ...], "peer_local_inflight": N}."""
    if not isinstance(doc, dict) or doc.get("peers") != "keyed":
        raise LanPolicyError('%s: expected {"peers": "keyed", "allow": [...]}' % path)
    allow = doc.get("allow")
    if not isinstance(allow, list):
        raise LanPolicyError("%s: allow must be a list of IP addresses or CIDRs" % path)
    nets = []
    for item in allow:
        try:
            nets.append(_keys_module().source_network(item))
        except (TypeError, ValueError):
            raise LanPolicyError("%s: allow entry %r is not an IP address or CIDR"
                                 % (path, item))
    cap = doc.get("peer_local_inflight", LAN_DEFAULT_LOCAL_INFLIGHT)
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        raise LanPolicyError("%s: peer_local_inflight must be a positive integer" % path)
    return LanPolicy(nets, cap)


class LanCache:
    """Per-process lan.json, re-read when its (mtime, size, inode) changes.

    lookup() -> None (no file: policy off) or a LanPolicy; raises
    LanPolicyError for a file that is there but unusable (the error is
    cached with the signature, so a broken file is not re-read per request)."""

    def __init__(self, path_fn=None) -> None:
        self._path_fn = path_fn or lan_path
        self._path = None
        self._sig = None
        self._value = None

    def lookup(self):
        path = self._path_fn()
        try:
            st = os.stat(path)
        except FileNotFoundError:
            if os.path.lexists(path):
                # A dangling symlink is a broken policy, not "off": fail closed.
                raise LanPolicyError("%s is a symlink to nothing" % path)
            self._path, self._sig, self._value = path, None, None
            return None
        except OSError as err:
            raise LanPolicyError("cannot stat %s: %s" % (path, err)) from err
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        if path != self._path or sig != self._sig:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    text = fh.read()
                try:
                    doc = json.loads(text)
                except ValueError as err:
                    raise LanPolicyError("%s is not valid JSON: %s" % (path, err))
                value = parse_lan_policy(doc, path)
            except LanPolicyError as err:
                value = err
            except OSError as err:
                value = LanPolicyError("cannot read %s: %s" % (path, err))
            self._path, self._sig, self._value = path, sig, value
        if isinstance(self._value, LanPolicyError):
            raise self._value
        return self._value


def _lan_cache():
    global _LAN_CACHE
    if _LAN_CACHE is None:
        _LAN_CACHE = LanCache()
    return _LAN_CACHE


def _lan_warn(err, stream=None, clock=None) -> bool:
    """One stderr line per distinct lan.json error per LAN_WARN_INTERVAL."""
    try:
        key = (type(err).__name__, str(err))
        now = (clock or time.monotonic)()
        last = _LAN_WARNED.get(key)
        if last is not None and now - last < LAN_WARN_INTERVAL:
            return False
        _LAN_WARNED[key] = now
        print("ferry-front: lan peers: %s: %s" % key, file=stream or sys.stderr)
        return True
    except Exception:
        return False


def is_provably_loopback(scope) -> bool:
    """A loopback peer with no proxy or tailscale header. Unlike
    is_host_caller this ignores credentials and X-Ferry-Client: it is about
    where the bytes came from, not who the caller says it is."""
    if not _is_loopback_client(scope):
        return False
    for key, _ in scope.get("headers") or []:
        name = bytes(key).lower()
        if name in _PROXY_HEADERS or name.startswith(b"tailscale-"):
            return False
    return True


def peer_address(scope):
    """The TCP peer as an ip_address (IPv4-mapped IPv6 folded to IPv4), or
    None when there is no usable peer."""
    client = scope.get("client")
    if not client:
        return None
    try:
        addr = ipaddress.ip_address(str(client[0]).split("%", 1)[0])
    except (TypeError, ValueError, IndexError):
        return None
    mapped = getattr(addr, "ipv4_mapped", None)
    return mapped or addr


def _in_any(addr, nets) -> bool:
    return addr is not None and any(addr.version == net.version and addr in net
                                    for net in nets)


def lan_policy_refusal(scope, policy):
    """(status, message, code) refusing this caller, or None to proceed.
    Called only with the policy on and a caller that is not provably loopback."""
    addr = peer_address(scope)
    if not _in_any(addr, policy.allow):
        return 403, ("this ferry host only serves allowlisted LAN peers; %s is not "
                     "in lan.json's allow list" % (addr or "this peer")), LAN_PEER_REFUSED
    entry = scope.get(KEY_ENTRY_SCOPE)
    if entry is None:
        return 401, ("this ferry host requires a device key (fk-...) from LAN "
                     "peers; create one on the host with: ferry keys add <name>"
                     ), LAN_KEY_REQUIRED
    sources = entry.get("sources")
    if sources:
        keys = _keys_module()
        nets = []
        for item in sources:
            try:
                nets.append(keys.source_network(item))
            except (TypeError, ValueError):
                pass   # validated at load; an unparseable entry admits nothing
        if not _in_any(addr, nets):
            return 403, ("ferry device key %r may not be used from %s"
                         % (entry.get("name"), addr)), LAN_PEER_REFUSED
    return None


def lan_gate(scope):
    """Policy check for one http/websocket request after authenticate().

    Returns (policy or None, refusal or None). `policy` is None when the
    policy is off or the caller is provably loopback (no limits apply)."""
    try:
        policy = _lan_cache().lookup()
    except Exception as err:
        if is_provably_loopback(scope):
            return None, None
        _lan_warn(err)
        return None, (403, "the ferry LAN peer policy (lan.json) is unreadable or "
                           "invalid, so LAN peers are refused until it is fixed "
                           "(see the host's front log)", LAN_POLICY_UNREADABLE)
    if policy is None or is_provably_loopback(scope):
        return None, None
    return policy, lan_policy_refusal(scope, policy)


def _positive_env(name):
    try:
        value = int((os.environ.get(name) or "").strip())
    except ValueError:
        return None
    return value if value >= 1 else None


def info_document(entry=None) -> dict:
    """GET /v1/ferry/info: the local lanes' context window (and peer cap)."""
    window = _positive_env("FERRY_LOCAL_WINDOW")
    if window is None:
        return {"models": {}}
    cap = _positive_env("FERRY_LOCAL_PEER_CAP")
    lanes = entry.get("lanes") if entry else None
    allowed = _keys_module().lane_allowed
    models = {}
    for lane in ("local-orch", "local-sub"):
        if not allowed(lanes, lane, lane):
            continue
        models[lane] = {"window": window}
        if cap is not None:
            models[lane]["cap"] = cap
    return {"models": models}


def is_local_model(model) -> bool:
    """A local lane by name, or one of its deployments addressed by id
    (litellm routes a `model` that equals a deployment's model_info.id
    straight to it, e.g. local-orch-mlx), so the peer cap cannot be skipped."""
    return isinstance(model, str) and (model in LOCAL_LANES or model.startswith("local-"))


def _inflight_acquire(name, lane, key_cap, local_cap, row_id=None):
    usage = _usage()
    try:
        return usage.acquire(name, lane, key_cap=key_cap, local_cap=local_cap,
                             local_lanes=tuple(sorted(LOCAL_LANES)), row_id=row_id)
    except Exception:
        _usage_forget(usage)
        raise


def _inflight_release(row_id) -> None:
    """Never raises: a lost release is reaped with its worker (or by age)."""
    last = None
    for attempt in range(3):
        try:
            usage = _usage()
            try:
                usage.release(row_id)
                return
            except Exception:
                _usage_forget(usage)
                raise
        except Exception as err:
            last = err
            time.sleep(0.2 * (attempt + 1))
    _key_warn(last)


async def _release_inflight(scope) -> None:
    """Free this request's in-flight slot, if it holds one. Same shape as
    _charge_tokens: submitted before the first await and shielded, so a
    client disconnect (task cancel) cannot drop the release."""
    row_id = scope.pop(INFLIGHT_SCOPE, None)
    acquire = scope.pop(INFLIGHT_JOB_SCOPE, None)
    if not row_id:
        return
    cancelled = False
    if acquire is not None:
        # Let a still-running insert land first (see _key_admit), even through
        # repeated cancels; the insert is bounded by the DB busy timeout.
        while not acquire.done():
            try:
                await asyncio.shield(acquire)
            except asyncio.CancelledError:
                cancelled = True
            except Exception:
                break
    try:
        job = asyncio.get_running_loop().run_in_executor(
            None, _inflight_release, row_id)
        await asyncio.shield(job)
    except Exception as err:
        _key_warn(err)
    if cancelled:
        raise asyncio.CancelledError()


_FLEET_WARNED: dict = {}
FLEET_WARN_INTERVAL = 60.0


def _fleet_warn(err, stream=None, clock=None, action="failed open") -> bool:
    """One stderr line per distinct error per FLEET_WARN_INTERVAL seconds.

    A broken fleets.json degrades the resolver (a corrupt file falls back to
    the first discovered fleet; anything else fails open), so without this
    the degradation is invisible; with a per-request line it would be a flood
    on the hot path. `action` names what the caller did about it, so the
    operator reading stderr sees the real outcome. Returns True when a line
    was written. Never raises."""
    try:
        key = (type(err).__name__, str(err))
        now = (clock or time.monotonic)()
        last = _FLEET_WARNED.get(key)
        if last is not None and now - last < FLEET_WARN_INTERVAL:
            return False
        _FLEET_WARNED[key] = now
        print("ferry-front: fleet resolution %s: %s: %s" % ((action,) + key),
              file=stream or sys.stderr)
        return True
    except Exception:
        return False


def _header_map(scope) -> dict:
    """ASGI request headers as {lowercased name: value}, last value wins."""
    out = {}
    try:
        for key, value in scope.get("headers") or []:
            out[bytes(key).lower()] = bytes(value)
    except Exception:
        return {}
    return out


def _rewrite_gemini_path(scope, model: str) -> None:
    """Point a Gemini-native generate request at `model` (a fleet lane).

    `path` and `raw_path` move together: Starlette routes on `path`, and a
    stale `raw_path` would disagree with it in anything that reads the raw
    form. The query string (alt=sse) is a separate scope key and untouched."""
    match = GEMINI_GENERATE_RE.fullmatch(scope.get("path", ""))
    if match is None:
        return
    new = "/v1beta/models/%s:%s" % (model, match.group("action"))
    scope["path"] = new
    if "raw_path" in scope:
        scope["raw_path"] = urllib.parse.quote(new, safe="/:").encode()


def _set_content_length(scope, length: int) -> None:
    """Replace content-length in a live ASGI scope after a body rewrite.

    litellm's stack reads the length from the scope, not from our replayed
    receive, so a rewrite that grows the body by the fleet prefix would be
    truncated to the original length without this.

    `transfer-encoding` goes too: the body has been buffered and is replayed as
    one non-chunked message, so leaving it beside a fresh content-length would
    put an invalid header pair in the scope.
    """
    try:
        headers = [(k, v) for k, v in (scope.get("headers") or [])
                   if bytes(k).lower() not in (b"content-length",
                                               b"transfer-encoding")]
        headers.append((b"content-length", str(length).encode()))
        scope["headers"] = headers
    except Exception:
        pass


class LaneCatalogueFilter:
    """ASGI middleware that filters the model listing and nothing else."""

    def __init__(self, app, public: frozenset[str], fleets=None, state=None,
                 messages_lanes=frozenset()) -> None:
        self.app = app
        self.public = public
        # Lanes served (or fallen back to) in the Anthropic Messages dialect:
        # see messages_dialect_lanes / strip_hosted_search.
        self.messages_lanes = frozenset(messages_lanes or ())
        # `fleets` is the discovery map {fleet: {lane: provider model}}; `state`
        # is the FleetState over fleets.json. BOTH default to the pre-fleets
        # behaviour: with `state is None` not one byte of a request is read or
        # rewritten, which is what keeps every test written before this feature
        # passing unchanged.
        self.fleets = fleets or {}
        self.state = state

    async def __call__(self, scope, receive, send):
        # Credentials before anything else, control plane included: a revoked
        # device key must not reach /v1/ferry/fleet either.
        if scope.get("type") in ("http", "websocket"):
            refused = authenticate(scope)
            if refused is not None:
                status, message = refused
                if scope.get("type") == "websocket":
                    # Close before accept: the server answers the upgrade 403.
                    return await send({"type": "websocket.close", "code": 1008})
                code = "route_not_allowed" if message == KEY_ROUTE_REFUSED else None
                return await self._reply(send, status, key_error_body(
                    scope.get("path", ""), status, message, code=code))
            # Keyed LAN peers: right after the credential check and before
            # anything else. Off (no lan.json) costs one stat.
            policy, refused = lan_gate(scope)
            if refused is not None:
                status, message, code = refused
                if scope.get("type") == "websocket":
                    return await send({"type": "websocket.close", "code": 1008})
                return await self._reply(send, status, key_error_body(
                    scope.get("path", ""), status, message, code=code))
            if policy is not None:
                scope[LAN_POLICY_SCOPE] = policy
        if scope.get("type") == "http" and scope.get("path") == INFO_PATH:
            return await self._info(scope, send)
        if scope.get("type") == "http" and scope.get("path") == KEYS_ENROLL_PATH:
            return await self._enroll(scope, receive, send)
        # The control plane first: GET /v1/ferry/chains, POST /v1/ferry/reorder,
        # and POST /v1/ferry/promote are answered HERE, before litellm ever sees
        # the request — litellm has no such routes and would 404 them, and more
        # importantly its auth layer would bill them as unknown model calls.
        # Loopback-only: mutating routing from the LAN is a non-starter.
        path = scope.get("path", "") if scope.get("type") == "http" else ""
        if path == FLEET_PATH:
            # Unlike the reorder/promote routes this one is deliberately
            # LAN-reachable: a client has to be able to move ITSELF. The
            # blast radius is bounded by identity — a POST can only ever
            # write the caller's own entry — and `default: true`, the one
            # host-wide write, is still loopback-only.
            headers = _header_map(scope)
            # A device key authenticate() admitted counts from whichever
            # source it came in (x-api-key, ?key=, …); _bearer_ok alone reads
            # Authorization only, which is unchanged for master and bare.
            key_admitted = (scope.get(KEY_ENTRY_SCOPE) is not None
                            and scope.get(KEY_SCOPE) not in ("", "master", None))
            if not key_admitted and not _bearer_ok(headers):
                return await self._reply(
                    send, 401, {"errors": ["bearer required"]})
            if self.state is None:
                return await self._reply(
                    send, 503, {"errors": ["no fleets in this config"]})
            method = scope.get("method", "GET").upper()
            identity = caller_identity(scope, headers)
            if method == "GET":
                try:
                    return await self._reply(
                        send, 200, self._locked_document(scope, headers, identity))
                except Exception as err:
                    return await self._reply(send, 503, {"errors": [str(err)]})
            if method != "POST":
                return await self._reply(
                    send, 405, {"errors": ["use GET or POST on %s" % FLEET_PATH]})
            raw = await self._read_body(receive, send)
            if raw is None:
                return
            try:
                doc = json.loads(raw)
            except Exception:
                doc = None
            bad = {"error": {"message": 'body needs a "fleet" key whose value '
                                        'is a fleet name or null',
                             "type": "ferry_fleet"}}
            if not isinstance(doc, dict) or "fleet" not in doc:
                return await self._reply(send, 400, bad)
            fleet = doc.get("fleet")
            if fleet is not None and not isinstance(fleet, str):
                return await self._reply(send, 400, bad)
            as_default = doc.get("default") is True
            if as_default and not _is_loopback_client(scope):
                return await self._reply(send, 403, {"error": {
                    "message": "the default is the host's to set",
                    "type": "ferry_fleet"}})
            locked = not is_host_caller(scope, headers)
            if locked and fleet is not None and fleet != LOCK_FLEET:
                return await self._reply(send, 403, {"error": {
                    "message": lock_message(fleet), "type": "ferry_fleet"}})
            if fleet is not None and fleet not in self.fleets:
                return await self._reply(send, 400, {"error": {
                    "message": "unknown fleet %r; fleets: %s" % (
                        fleet, ", ".join(self.fleets)),
                    "type": "ferry_fleet"}})
            if as_default and fleet is None:
                return await self._reply(send, 400, {"error": {
                    "message": "the default needs a fleet name, not null",
                    "type": "ferry_fleet"}})
            try:
                if as_default:
                    self.state.set_default(fleet)
                else:
                    self.state.set_selection(identity, fleet)
                return await self._reply(
                    send, 200, self._locked_document(scope, headers, identity))
            except Exception as err:
                return await self._reply(send, 503, {"errors": [str(err)]})
        if path in (REORDER_CHAINS_PATH, REORDER_PATH,
                    PROMOTE_CHAINS_PATH, PROMOTE_PATH):
            if not _is_loopback_client(scope):
                return await self._reply(
                    send, 403, {"errors": ["ferry control plane is loopback-only"]})
            if path == REORDER_CHAINS_PATH:
                if scope.get("method", "GET").upper() != "GET":
                    return await self._reply(
                        send, 405, {"errors": ["use GET for chains"]})
                return await self._reply(
                    send, 200, {"chains": chain_signature(_live_router())})
            if path == PROMOTE_CHAINS_PATH:
                # Preview: what a promote WOULD do, without touching anything.
                # The dash shows this before the user confirms.
                if scope.get("method", "GET").upper() != "POST":
                    return await self._reply(
                        send, 405, {"errors": ["use POST for promote preview"]})
                body = await self._read_body(receive, send)
                if body is None:
                    return
                lane, hop, ids, err = parse_promote_body(body)
                if err is not None:
                    return await self._reply(send, 400, {"errors": [err]})
                router = _live_router()
                if router is None:
                    return await self._reply(
                        send, 503, {"errors": ["proxy router not ready"]})
                errs = validate_promote(router, lane, hop, ids)
                if errs:
                    return await self._reply(send, 409, {"errors": errs})
                lane_dep = _deployment_dict(router, lane)
                hop_dep = _deployment_dict(router, hop)
                return await self._reply(send, 200, {
                    "ok": True,
                    "lane": lane, "hop": hop,
                    "old_lane_model": (lane_dep.get("litellm_params") or {}).get("model"),
                    "old_hop_model": (hop_dep.get("litellm_params") or {}).get("model"),
                    "note": "Confirm to swap: the two backends trade names "
                            "under fresh ids; chains are untouched.",
                })
            if path in (REORDER_PATH, PROMOTE_PATH) and \
                    scope.get("method", "GET").upper() != "POST":
                return await self._reply(
                    send, 405, {"errors": ["use POST here"]})
            if path == PROMOTE_PATH:
                body = await self._read_body(receive, send)
                if body is None:
                    return
                lane, hop, ids, err = parse_promote_body(body)
                if err is not None:
                    return await self._reply(send, 400, {"errors": [err]})
                router = _live_router()
                if router is None:
                    return await self._reply(
                        send, 503, {"errors": ["proxy router not ready"]})
                ok, errs, id_map = service_promote(router, lane, hop, ids)
                if not ok:
                    return await self._reply(send, 409, {"errors": errs})
                return await self._reply(send, 200, {
                    "ok": True, "lane": lane, "hop": hop,
                    "ids": id_map,
                    "chains": chain_signature(router),
                    "note": "Live backends swapped (chains untouched); the "
                            "config file is unchanged — Apply in ferry-dash "
                            "writes the same swap (same ids %s) into "
                            "litellm.yaml so a restart keeps it." % (id_map,),
                })
            # REORDER_PATH from here on.
            body = await self._read_body(receive, send)
            if body is None:
                return
            chains, err = parse_reorder_body(body)
            if err is not None:
                return await self._reply(send, 400, {"errors": [err]})
            router = _live_router()
            if router is None:
                return await self._reply(
                    send, 503, {"errors": ["proxy router not ready"]})
            ok, errs = service_reorder(router, chains)
            if not ok:
                return await self._reply(send, 409, {"errors": errs})
            return await self._reply(send, 200, {
                "ok": True, "chains": chain_signature(router),
                "note": "Live chains updated; the config file is unchanged — "
                        "Apply in ferry-dash also writes litellm.yaml so a "
                        "restart keeps this order.",
            })
        if scope.get("type") == "http" and is_inference_path(path):
            return await self._inference(scope, receive, send)
        # Non-inference routes retain their direct handoff; only the catalogue
        # buffers a response for filtering.
        if (not self.public or scope.get("type") != "http"
                or scope.get("path") not in MODEL_LIST_PATHS):
            return await self.app(scope, receive, send)

        fleet = self._catalogue_fleet(scope)
        chunks: list[bytes] = []
        start_message: dict | None = None

        async def capture(message):
            nonlocal start_message
            if message["type"] == "http.response.start":
                start_message = message
                return
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                await self._flush(send, start_message, b"".join(chunks), fleet)
                return
            await send(message)

        await self.app(scope, receive, capture)

    async def _inference(self, scope, receive, send):
        """Own observation through buffering, downstream sends and cancellation."""
        strip = strip_headers_enabled() and not _is_loopback_client(scope)
        collector = module = token = None
        tapped = None
        emit = tap_enabled()
        # A device-key request is metered whether or not the event tap is on:
        # its token budget must not depend on FERRY_EVENTS.
        metered = scope.get(KEY_ENTRY_SCOPE) is not None
        if emit or metered:
            started_at = time.monotonic()
            try:
                module = _metrics_module()
                metrics_cls = (_gemini_metrics_class(module)
                               if gemini_lane(scope.get("path", "")) is not None
                               else module.RequestMetrics)
                collector = metrics_cls(started_at=started_at, clock=time.monotonic)
                token = module.CURRENT_METRICS.set(collector)
            except Exception as err:
                collector = None
                if metered:
                    # Known gap (parked): this request is admitted and its RPM
                    # counted, but with no collector it is charged 0 tokens.
                    _key_warn(RuntimeError(
                        "token metering unavailable, device-key requests are "
                        "not charged tokens: %s: %s" % (type(err).__name__, err)))
            tapped = self._tapped(scope, send, strip, collector, emit=emit)
            send = tapped
        elif strip:
            send = self._stripping(send)
        try:
            receive = await self._fleet_rewrite(scope, receive, send, collector)
            if receive is not None:
                return await self.app(scope, receive, send)
        finally:
            try:
                try:
                    if tapped is not None:
                        tapped.finish(False)
                        # The single charge, after self.app has returned and
                        # so outside Starlette's stream cancel scope; shielded.
                        await _charge_tokens(scope, tapped.take_observed())
                finally:
                    if token is not None:
                        module.CURRENT_METRICS.reset(token)
            finally:
                # A LAN peer's in-flight slot (only when _key_admit took one);
                # also on an upstream exception or a client disconnect.
                if scope.get(INFLIGHT_SCOPE):
                    await _release_inflight(scope)

    async def _info(self, scope, send):
        """GET /v1/ferry/info, answered here and never forwarded.

        A provably loopback caller needs no credential. Off box, it follows
        the door: with no master key and no lan.json, the door serves a bare
        caller everywhere, so this route does too; otherwise a valid device
        key or the master is needed (authenticate() already ran, and with
        lan.json on, the gate already refused a non-key peer)."""
        path = INFO_PATH
        entry = scope.get(KEY_ENTRY_SCOPE)
        keyless_door = (not (os.environ.get("LITELLM_MASTER_KEY") or "").strip()
                        and scope.get(LAN_POLICY_SCOPE) is None)
        if not is_provably_loopback(scope) and entry is None \
                and scope.get(KEY_SCOPE) != "master" and not keyless_door:
            return await self._reply(send, 401, key_error_body(
                path, 401, "%s needs a ferry device key or the master key" % path))
        if scope.get("method", "GET").upper() != "GET":
            return await self._reply(send, 405, key_error_body(
                path, 405, "use GET on %s" % path, code="method_not_allowed",
                openai_type="invalid_request_error"))
        try:
            doc = info_document(entry)
        except Exception as err:
            return await self._reply(send, 503, key_error_body(path, 503, str(err)))
        return await self._reply(send, 200, doc)

    async def _read_body(self, receive, send):
        """Read a full request body, or reply 400 and return None."""
        body = b""
        try:
            while True:
                msg = await receive()
                body += msg.get("body", b"")
                if not msg.get("more_body"):
                    return body
        except Exception:
            await self._reply(
                send, 400, {"errors": ["could not read request body"]})
            return None

    async def _enroll(self, scope, receive, send):
        """Mint a device key for client-bootstrap.sh. Master key only.

        `_bearer_ok` is deliberately NOT the gate: authenticate() has already
        rewritten a device key's credential to the master, so only the
        ORIGINAL credential class tells the real master apart —
        scope["ferry.key"] == "master" with no scope["ferry.key_entry"] (an
        admitted device key always carries one; the store also reserves the
        name "master"). With no master configured, only a bare loopback
        caller may enroll. Every error is an OpenAI-family body."""
        def fail(status, message, otype, code):
            return self._reply(send, status, key_error_body(
                KEYS_ENROLL_PATH, status, message, code=code, openai_type=otype))

        if scope.get("method", "GET").upper() != "POST":
            return await fail(405, "use POST on %s" % KEYS_ENROLL_PATH,
                              "invalid_request_error", "method_not_allowed")
        is_master = (scope.get(KEY_SCOPE) == "master"
                     and KEY_ENTRY_SCOPE not in scope)
        if _master_key():
            if not is_master:
                return await fail(401, "enrolling a device key needs the master key",
                                  "invalid_request_error", "invalid_api_key")
        elif (not _is_loopback_client(scope) or scope.get(KEY_SCOPE)
              or KEY_ENTRY_SCOPE in scope):
            return await fail(403, "no master key is configured; enroll from "
                                   "the host itself",
                              "invalid_request_error", "enroll_not_allowed")
        # Counted here, not in the shared _read_body: stop buffering the
        # moment the body passes KEYS_ENROLL_MAX_BODY.
        raw = b""
        try:
            while True:
                msg = await receive()
                raw += msg.get("body", b"")
                if len(raw) > KEYS_ENROLL_MAX_BODY:
                    return await fail(413, "enroll bodies are limited to %d bytes"
                                           % KEYS_ENROLL_MAX_BODY,
                                      "invalid_request_error", "body_too_large")
                if not msg.get("more_body"):
                    break
        except Exception:
            return await fail(400, "could not read request body",
                              "invalid_request_error", "invalid_body")
        try:
            doc = json.loads(raw)
        except Exception:
            doc = None
        if not isinstance(doc, dict) or not isinstance(doc.get("name"), str):
            return await fail(400, 'body needs {"name": "<device>"}',
                              "invalid_request_error", "invalid_key_name")
        replace = doc.get("replace") is True
        keys = None
        try:
            keys = _keys_module()
            name, token = keys.add(doc["name"], unique=not replace,
                                   replace=replace)
        except Exception as err:
            if isinstance(err, getattr(keys, "KeyNameError", ())):
                return await fail(400, str(err), "invalid_request_error",
                                  "invalid_key_name")
            _key_warn(err)
            return await fail(503, "the ferry key store is unwritable: %s" % err,
                              "server_error", "key_store_unavailable")
        # The only response that ever carries a plaintext key: never cache it.
        return await self._reply(send, 200, {"name": name, "key": token},
                                 headers=[(b"cache-control", b"no-store")])

    def _locked_document(self, scope, headers, identity) -> dict:
        """state.document, with `fleet` forced to LOCK_FLEET for a non-host
        caller: that is what its bare lanes really resolve to."""
        doc = self.state.document(identity)
        if not is_host_caller(scope, headers):
            doc["fleet"] = LOCK_FLEET
        return doc

    async def _fleet_rewrite(self, scope, receive, send, collector=None):
        """Resolve this request's fleet and return a one-shot replay `receive`.

        Returns None when a reply has already been sent (a 400 for an unknown
        fleet), in which case the caller must return immediately. The body is
        fully buffered here — chat bodies are not streamed uploads — and every
        failure mode short of an unreadable socket replays the ORIGINAL bytes.
        """
        body = await self._read_body(receive, send)
        if body is None:
            return None
        out = body
        try:
            doc = json.loads(body)
        except Exception:
            doc = None
        if collector is not None:
            try:
                collector.set_request(doc, scope.get("path", ""))
            except Exception:
                pass
        found = []
        changed = False
        if isinstance(doc, dict) and isinstance(doc.get("tools"), list):
            # Auto-comply. The front cannot know which fallback hop litellm
            # will pick, so the patch is unconditional on the lane AND on the
            # tap: FERRY_EVENTS is off by default and the outage it prevents
            # does not care. `doc` is patched in place and re-serialized below,
            # once, together with any fleet model rewrite.
            #
            # Fail-open, and fail-open to the ORIGINAL BYTES: a pass that blows
            # up halfway could have mutated `doc`, so the document is reparsed
            # rather than trusted. A comply pass that raises costs the fix, not
            # the request.
            try:
                comply = _comply_fn()
                found = comply(doc) if comply is not None else []
                changed = bool(found)
            except Exception:
                found = []
                changed = False
                try:
                    doc = json.loads(body)
                except Exception:
                    doc = None
        requested = doc.get("model") if isinstance(doc, dict) else None
        gemini = gemini_lane(scope.get("path", ""))
        if gemini is not None:
            # litellm serves the PATH model on Gemini-native generate, so the
            # lane check reads the path, never a body `model` (which could
            # name an allowed lane while the path names another).
            requested = gemini
        if isinstance(doc, dict) and tap_enabled():
            # The record still NAMES what was found — now with `fixed` per
            # entry — so a lane that hangs for one client stays traceable to
            # that client's payload. Stashed on the scope for _tapped.
            try:
                if _tap() is not None:
                    scope[SCHEMA_WARNINGS_KEY] = found
            except Exception:
                pass
        headers = _header_map(scope)
        locked = not is_host_caller(scope, headers)
        if locked and isinstance(doc, dict):
            # Marker for the per-deployment hook: a non-host request must never
            # reach a Chinese deployment, even through a non-fleet model name.
            mark_domestic_only(doc)
            changed = True
        path_model = None
        if gemini is not None:
            # Same precedence and failure modes as the body-model branch
            # below, applied to the path lane; the resolved `<fleet>.<lane>`
            # is written back into the PATH, which is what litellm routes on.
            path_model = gemini
            if self.state is not None:
                header_fleet = headers.get(FLEET_HEADER, b"").decode(
                    "utf-8", "replace").strip()
                try:
                    resolved = resolve_model(
                        gemini, header_fleet, caller_identity(scope, headers),
                        self.state, locked=locked)
                except ResolveError as err:
                    await self._reply(send, 403 if isinstance(err, FleetLockError)
                                      else 400, {"error": {
                        "message": str(err.args[0]), "type": "ferry_fleet"}})
                    return None
                except Exception as err:
                    _fleet_warn(err)
                    resolved = None
                if resolved:
                    path_model = resolved
            if path_model != gemini:
                _rewrite_gemini_path(scope, path_model)
            if isinstance(doc, dict) and "model" in doc and doc["model"] != path_model:
                # Ignored by litellm 1.99 (the path wins), pinned anyway so a
                # future precedence change cannot serve an unchecked lane.
                doc["model"] = path_model
                changed = True
        if (self.state is not None and gemini is None and isinstance(doc, dict)
                and isinstance(doc.get("model"), str)):
            header_fleet = headers.get(FLEET_HEADER, b"").decode(
                "utf-8", "replace").strip()
            try:
                resolved = resolve_model(
                    doc["model"], header_fleet,
                    caller_identity(scope, headers), self.state, locked=locked)
            except ResolveError as err:
                await self._reply(send, 403 if isinstance(err, FleetLockError)
                                  else 400, {"error": {
                    "message": str(err.args[0]), "type": "ferry_fleet"}})
                return None
            except Exception as err:
                # Last-resort net for the UNEXPECTED. A FleetStateError no
                # longer arrives here: resolve_model now absorbs it and serves
                # the first discovered fleet, because after the §8 migration
                # there is no bare `heavy` deployment left and a bare-lane
                # passthrough would be a total cloud-lane outage. Anything
                # else still fails open — but says so once per interval, or
                # the degradation is invisible.
                _fleet_warn(err)
                resolved = None
            if resolved and resolved != doc["model"]:
                doc["model"] = resolved
                changed = True
        if (self.messages_lanes and isinstance(doc, dict)
                and scope.get("path") in RESPONSES_PATHS
                and doc.get("model") in self.messages_lanes):
            # After fleet resolution, so the check sees `domestic.heavy`, not
            # the bare `heavy` the client sent. Recorded beside the schema
            # findings so the event record names the drop.
            dropped = strip_hosted_search(doc)
            if dropped:
                changed = True
                found = list(found) + dropped
                if tap_enabled():
                    try:
                        if _tap() is not None:
                            scope[SCHEMA_WARNINGS_KEY] = found
                    except Exception:
                        pass
        if isinstance(doc, dict) and scope.get("path") in RESPONSES_PATHS:
            # Codex agent_message payloads (see rewrite_agent_message_payload).
            # Fail-open: the helper assigns doc["input"] only once it holds a
            # complete rebuilt list, so a failure leaves `doc` as it was and
            # `changed` untouched. The edits already made above (fleet model,
            # complied schemas) are NOT thrown away by reparsing, and with no
            # other edit the ORIGINAL bytes go upstream.
            try:
                if rewrite_agent_message_payload(doc):
                    changed = True
            except Exception:
                pass
        entry = scope.get(KEY_ENTRY_SCOPE)
        if entry is not None:
            if gemini is not None:
                resolved = path_model
            else:
                resolved = doc.get("model") if isinstance(doc, dict) else None
            if not await self._key_admit(scope, send, entry, requested, resolved):
                return None
        metered = entry is not None and isinstance(doc, dict)
        stream_paths = ("/v1/chat/completions", "/chat/completions")
        if metered:
            # A metered stream must carry a usage chunk or it is charged 0.
            # litellm 1.99 (common_request_processing
            # _stream_usage_tracking_updates) only adds include_usage for
            # chat, and strips its own usage chunk back out when the client
            # did not ask; legacy completions stream no usage unless asked.
            # /v1/responses (response.completed) and /v1/messages
            # (message_start/message_delta) always report usage in-stream.
            stream_paths += ("/v1/completions", "/completions")
            stream = doc.get("stream")
            if (type(stream) in (int, float) and stream == 1
                    and scope.get("path") in stream_paths):
                # litellm's usage injection keys on `stream is True`, yet the
                # proxy still streams whatever response comes back as an
                # iterator (_is_streaming_response), so `1` could stream
                # with no usage chunk. Normalise it to the real boolean.
                doc["stream"] = True
                changed = True
            if (doc.get("stream") is True and scope.get("path") in stream_paths
                    and not isinstance(doc.get("stream_options"), (dict, type(None)))):
                doc.pop("stream_options")   # unusable; rebuilt just below
                changed = True
        if ((tap_enabled() or metered) and isinstance(doc, dict)
                and doc.get("stream") is True
                and scope.get("path") in stream_paths):
            options = doc.get("stream_options")
            if options is None or isinstance(options, dict):
                options = dict(options or {})
                if options.get("include_usage") is not True:
                    options["include_usage"] = True
                    doc["stream_options"] = options
                    changed = True
        if changed:
            # One serialization for both edits — the fleet model and the
            # complied tool schemas live on the same parsed document. Compact
            # separators, exactly as rewrite_body_model produces.
            try:
                out = json.dumps(doc, separators=(",", ":")).encode()
            except Exception:
                out = body
        if out != body:
            _set_content_length(scope, len(out))

        replayed = False

        async def replay():
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": out,
                        "more_body": False}
            return await receive()

        return replay

    async def _key_admit(self, scope, send, entry, requested, resolved) -> bool:
        """Lane, RPM and budget gate for a device key. False = already replied.

        An unparseable body has no model, so a lane-restricted key is refused
        (fail-closed). The usage DB runs in a worker thread; any failure there
        is a 503 for this key only."""
        path = scope.get("path", "")
        name = scope.get(KEY_SCOPE, "")
        lanes = entry.get("lanes")
        if not _keys_module().lane_allowed(lanes, requested, resolved):
            await self._reply(send, 403, key_error_body(path, 403,
                "ferry device key %r may not use model %r (allowed lanes: %s)"
                % (name, requested, ", ".join(lanes or []))))
            return False
        policy = scope.get(LAN_POLICY_SCOPE)
        if policy is not None:
            # Starvation guard for LAN peers (non-loopback, policy on): the
            # local lanes are shared by every peer, the key's own
            # concurrency by its requests on any lane. Before the RPM admit,
            # so a request refused here is not counted against the minute.
            local = is_local_model(resolved)
            key_cap = entry.get("concurrency")
            local_cap = policy.peer_local_inflight if local else None
            if key_cap is not None or local_cap is not None:
                # The id is on the scope BEFORE the thread hop: a cancel while
                # the insert runs still leaves _inference's finally an id to
                # delete.
                row_id = scope[INFLIGHT_SCOPE] = uuid.uuid4().hex
                # The insert runs as a future kept on the scope: a cancel here
                # does not stop the thread, so the release awaits this future
                # before it deletes, or it could run first and orphan the row.
                job = asyncio.get_running_loop().run_in_executor(
                    None, _inflight_acquire, name,
                    # One bucket for every local deployment id, so the store's
                    # local count sees them.
                    "local-orch" if local and resolved not in LOCAL_LANES else resolved,
                    key_cap, local_cap, row_id)
                scope[INFLIGHT_JOB_SCOPE] = job
                try:
                    verdict, _ = await asyncio.shield(job)
                except Exception as err:
                    _key_warn(err)
                    await self._reply(send, 503, key_error_body(path, 503,
                        "the ferry key usage store is unavailable, so device keys "
                        "are refused until it is fixed (see the host's front log)"))
                    return False
                if not verdict.ok:
                    scope.pop(INFLIGHT_SCOPE, None)   # nothing was inserted
                    scope.pop(INFLIGHT_JOB_SCOPE, None)
                    if verdict.reason == "concurrency":
                        message = ("ferry device key %r already has %s requests in "
                                   "flight (its concurrency limit)" % (name, key_cap))
                    else:
                        message = ("the host's local model is busy with %s LAN peer "
                                   "requests; retry shortly" % local_cap)
                    retry = [(b"retry-after",
                              str(max(1, int(verdict.retry_after))).encode())]
                    await self._reply(send, 429, key_error_body(path, 429, message,
                        code="rate_limit_exceeded"), retry)
                    return False
                # _inference's finally releases the row, whatever happens next.
        try:
            verdict = await asyncio.to_thread(
                _usage_admit, name, entry.get("rpm"), entry.get("budget_tokens"))
        except Exception as err:
            _key_warn(err)
            await self._reply(send, 503, key_error_body(path, 503,
                "the ferry key usage store is unavailable, so device keys are "
                "refused until it is fixed (see the host's front log)"))
            return False
        if not verdict.ok:
            retry = [(b"retry-after", str(max(1, int(verdict.retry_after))).encode())]
            if verdict.reason == "budget":
                doc = key_error_body(path, 429,
                    "ferry device key %r has used its monthly budget of %s tokens"
                    % (name, entry.get("budget_tokens")),
                    code="insufficient_quota", openai_type="insufficient_quota")
            else:
                doc = key_error_body(path, 429,
                    "ferry device key %r is over its limit of %s requests per minute"
                    % (name, entry.get("rpm")))
            await self._reply(send, 429, doc, retry)
            return False
        scope[KEY_ADMITTED_SCOPE] = True
        return True

    def _catalogue_fleet(self, scope):
        """The fleet whose lanes this caller's bare names should mean.

        Same precedence as the inference path, minus the model-shaped rules:
        header > sticky > default. Returns None — meaning "just filter, as
        before" — for any unknown fleet NAME, and for any unexpected failure,
        because a catalogue read must never be the thing that takes the front
        door down. A mid-run corrupt fleets.json is NOT in that bucket: it
        degrades to the first discovered fleet, symmetric with resolve_model,
        so the bare lanes stay listed.
        """
        if self.state is None or not self.fleets:
            return None
        try:
            headers = _header_map(scope)
            if not is_host_caller(scope, headers):
                # A locked caller's bare names mean LOCK_FLEET whatever it
                # sends; the inference path refuses the header outright.
                return LOCK_FLEET if LOCK_FLEET in self.fleets else None
            fleet = headers.get(FLEET_HEADER, b"").decode(
                "utf-8", "replace").strip()
            if not fleet:
                fleet = self.state.selection_for(
                    caller_identity(scope, headers)) or self.state.default()
            return fleet if fleet in self.fleets else None
        except FleetStateError as err:
            # Symmetric with resolve_model: the file was readable at startup,
            # so this is a mid-run corruption, and degrading to the first
            # discovered fleet keeps the bare heavy/medium/flash/super-flash entries
            # in /v1/models instead of making them vanish in lockstep with the
            # inference path. _fleet_warn rate-limits to one line per distinct
            # error per interval, so the polled catalogue cannot flood.
            _fleet_warn(err, action="fell back to the first fleet")
            return self.state._first_fleet() or None
        except Exception as err:
            # Anything unexpected still fails open to plain filtering — but not
            # SILENTLY. An unknown fleet NAME does not come through here: that
            # is an expected fallback, not a degradation.
            _fleet_warn(err)
            return None

    async def _reply(self, send, status, doc, headers=None):
        body = json.dumps(doc).encode()
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"),
                        (b"content-length", str(len(body)).encode())]
                       + list(headers or []),
        })
        await send({"type": "http.response.body", "body": body,
                    "more_body": False})

    def _stripping(self, send):
        """Wrap `send` to drop the identity headers on http.response.start.

        Only the start message is touched, and only its header list — bodies
        forward by identity, so a streamed token is never funnelled through a
        rewrite. Fail-open: any error forwards the original message.
        """

        async def stripping(message):
            if message.get("type") == "http.response.start":
                try:
                    message = _strip_headers(message)
                except Exception:
                    pass
            return await send(message)

        return stripping

    def _tapped(self, scope, send, strip=False, collector=None, emit=True):
        """Passively observe bounded response data; emit after final send.

        Original chunks and ordering survive unchanged. A failed/unfinished
        response still emits observed numeric data; observation failures never
        hide application or downstream-send exceptions.

        `emit=False` meters without an event record (a device key with the
        tap off). `finish` runs once and only RECORDS the observed numbers;
        `take_observed()` hands them to _inference's finally, which charges
        them to the key via _charge_tokens, off the event loop.
        """
        rec = None
        nbytes = 0
        emitted = False
        settled = None

        def finish(complete):
            nonlocal rec, emitted, settled
            if emitted:
                return None
            emitted = True
            observed = {}
            if collector is not None:
                try:
                    observed = collector.finish(complete=complete) or {}
                except Exception:
                    observed = {}
            settled = observed
            if not emit:
                return observed
            try:
                tap = _tap()
                if tap is None:
                    return observed
                if rec is None:
                    client = scope.get("client") or ("", 0)
                    rec = tap.record_from_headers([], client[0], scope.get("path", ""), 0)
                rec["schema_warnings"] = scope.get(SCHEMA_WARNINGS_KEY, [])
                rec["resp_bytes"] = nbytes
                rec["response_complete"] = bool(complete)
                rec.update(observed)
                rec["key"] = scope.get(KEY_SCOPE, "")
                tap.offer(rec)
            except Exception:
                pass
            return observed

        async def tapped(message):
            nonlocal rec, nbytes
            mtype = message.get("type")
            if mtype == "http.response.start":
                if emit:
                    try:
                        tap = _tap()
                        if tap is not None:
                            client = scope.get("client") or ("", 0)
                            rec = tap.record_from_headers(message.get("headers") or [],
                                client[0], scope.get("path", ""), message.get("status", 0))
                    except Exception:
                        pass
                if collector is not None:
                    try:
                        collector.start_response(message.get("headers") or [], message.get("status", 0))
                    except Exception:
                        pass
                if strip:
                    try:
                        message = _strip_headers(message)
                    except Exception:
                        pass
            elif mtype == "http.response.body":
                try:
                    nbytes += len(message.get("body", b""))
                except Exception:
                    pass
                if collector is not None:
                    try:
                        collector.feed(message.get("body", b""))
                    except Exception:
                        pass
            result = await send(message)
            if mtype == "http.response.body" and not message.get("more_body"):
                # Record only: nothing may be awaited here, because this task
                # is cancelled at stream end (see _charge_tokens). The charge
                # happens in _inference's finally.
                finish(True)
            return result

        def take_observed():
            """The observed numbers from the one finish(), handed out once."""
            nonlocal settled
            out, settled = settled, None
            return out

        tapped.finish = finish
        tapped.take_observed = take_observed
        return tapped

    async def _flush(self, send, start_message, body: bytes, fleet=None) -> None:
        if fleet is None:
            filtered = filter_catalogue(body, self.public)
        else:
            filtered = synthesize_catalogue(body, self.public, self.fleets, fleet)
        out = body if filtered is None else filtered

        headers = []
        for key, value in (start_message or {}).get("headers", []):
            if key.lower() == b"content-length":
                continue
            headers.append((key, value))
        headers.append((b"content-length", str(len(out)).encode()))

        await send({
            "type": "http.response.start",
            "status": (start_message or {}).get("status", 200),
            "headers": headers,
        })
        await send({"type": "http.response.body", "body": out, "more_body": False})


def should_wrap(public) -> bool:
    """Whether the middleware has any job at all.

    A non-empty public set means catalogue filtering. An enabled tap means
    events. Header stripping (on by default) means lane-name confidentiality.
    The reorder hot-swap always needs the middleware: POST /v1/ferry/reorder
    and GET /v1/ferry/chains are answered in LaneCatalogueFilter.__call__,
    before the request ever reaches litellm — so a config that needs none of
    the other three still wraps, or the dash loses its one no-restart write
    path. With none of the four, plain litellm is handed back untouched.

    This exists as its own predicate because `build_app` used to return the raw
    app whenever no lane was marked public — which silently disabled the event
    tap on every config that does not use `model_info: {public: true}`. The unit
    tests could not catch it: they construct LaneCatalogueFilter directly and
    never call build_app, so the object worked while the app never installed it.
    Caught by a live run under the real loader, 2026-08-30.
    """
    return bool(public) or tap_enabled() or strip_headers_enabled() or True


def log_fleet_gaps(fleets, stream=None) -> list:
    """Print each fleet's missing cloud lane to stderr; return the gap list.

    A typo in a fleet prefix degrades ONE lane in ONE fleet (that lane 400s
    with the fleet's real lane list) rather than taking the front door down,
    so the only thing left to do about it is say so at startup, loudly, once
    per worker. Never raises: a startup log is not worth an outage.
    """
    gaps = fleet_gaps(fleets)
    try:
        out = stream if stream is not None else sys.stderr
        for gap in gaps:
            out.write("ferry_front: %s\n" % gap)
        flush = getattr(out, "flush", None)
        if flush is not None:
            flush()
    except Exception:
        pass
    return gaps


def log_fleet_public_gap(fleets, public, stream=None) -> bool:
    """Say so at startup when fleets exist but no lane is marked public.

    The bare heavy/medium/flash/super-flash entries in /v1/models are SYNTHESISED
    from `model_info: {public: true}`. Without that flag the catalogue lists
    only dotted fleet lanes, and `ferry opencode`'s catalogue check, `ferry
    status` and host-reset's verifier — all of which match bare names — report
    the lanes missing, with no error anywhere, because "no public lanes" is
    itself a legitimate config. One startup line is the only available signal.

    Never raises, same as log_fleet_gaps: a startup log is not worth an outage.
    """
    if not fleets or public:
        return False
    try:
        out = stream if stream is not None else sys.stderr
        out.write("ferry_front: fleets %s discovered but no lane carries "
                  "model_info.public: true; /v1/models will list no bare "
                  "heavy/medium/flash/super-flash\n" % (", ".join(fleets),))
        flush = getattr(out, "flush", None)
        if flush is not None:
            flush()
    except Exception:
        pass
    return True


def _load_state_or_die(state):
    """Spec §4: an unparsable fleets.json is a STARTUP error, never a silent
    fall-through. Read it once here so the FleetStateError (whose message
    already carries the path) propagates out of build_app and the worker
    refuses to come up, instead of every request discovering the corruption
    one warn-line at a time. A MISSING file is not an error — load() returns
    the empty document for it.

    Factored out of build_app only because build_app imports litellm and so
    cannot be exercised by the unit suite.
    """
    if state is not None:
        state.load()
    return state


def _copilot_engine():
    return _front_sibling("ferry_copilot_auth")


def copilot_failure_is_401(kwargs) -> bool:
    """True when a failed call went to a github_copilot deployment and the
    upstream (or ferry's own auth refusal) answered 401."""
    if not isinstance(kwargs, dict):
        return False
    lp = kwargs.get("litellm_params") if isinstance(kwargs.get("litellm_params"), dict) else {}
    provider = kwargs.get("custom_llm_provider") or lp.get("custom_llm_provider")
    model = str(kwargs.get("model") or lp.get("model") or "")
    if provider != "github_copilot" and not model.startswith("github_copilot/"):
        return False
    exc = kwargs.get("exception")
    return getattr(exc, "status_code", None) == 401


def _copilot_rejected_token(kwargs):
    """The Copilot token the failed call carried, when litellm recorded it, so
    invalidate() leaves a newer token alone. None = unknown (drop the cache)."""
    lp = kwargs.get("litellm_params") if isinstance(kwargs.get("litellm_params"), dict) else {}
    for tok in (kwargs.get("api_key"), lp.get("api_key")):
        if isinstance(tok, str) and tok:
            return tok
    return None


def _install_copilot_401_callback(callbacks=None, logger_base=None):
    try:
        if callbacks is None:
            import litellm
            callbacks = litellm.callbacks
        if logger_base is None:
            from litellm.integrations.custom_logger import CustomLogger
            logger_base = CustomLogger
    except Exception:
        return
    if any(getattr(c, "_ferry_copilot_401", False) for c in callbacks):
        return

    class CopilotTokenOn401(logger_base):
        _ferry_copilot_401 = True

        def log_failure_event(self, kwargs, response_obj, start_time, end_time):
            if copilot_failure_is_401(kwargs):
                try:
                    _copilot_engine().invalidate(token=_copilot_rejected_token(kwargs))
                except Exception:
                    pass

        async def async_log_failure_event(self, kwargs, response_obj, start_time, end_time):
            # invalidate() takes the token file lock, which an exchange may
            # hold for seconds; never wait for it on the event loop.
            import asyncio
            await asyncio.to_thread(self.log_failure_event, kwargs, response_obj,
                                    start_time, end_time)

    callbacks.append(CopilotTokenOn401())


def _copilot_auth_exception(e, model):
    """litellm exception for a refused Copilot credential, keeping its status:
    401 not signed in / sign-in rejected, 403 no Copilot seat, else 503
    (GitHub unreachable or failing). Clients and the router's cooldown treat
    those differently, so a GitHub outage must not read as "sign in again"."""
    import httpx
    from litellm.exceptions import (AuthenticationError, PermissionDeniedError,
                                    ServiceUnavailableError)
    status = getattr(e, "status_code", None) or 401
    msg = str(e)
    if status == 401:
        return AuthenticationError(message=msg, llm_provider="github_copilot", model=model)
    if status in (403, 404):
        resp = httpx.Response(403, request=httpx.Request("POST", "https://api.githubcopilot.com"))
        return PermissionDeniedError(message=msg, llm_provider="github_copilot", model=model, response=resp)
    return ServiceUnavailableError(message=msg, llm_provider="github_copilot", model=model)


def install_copilot_auth_hook(authenticator_class=None, errors=None, config_classes=None,
                              callbacks=None):
    """Point litellm's github_copilot Authenticator at ferry's token engine (#15).

    litellm's own Authenticator (llms/github_copilot/authenticator.py, 1.99.0)
    falls back to a device-code sign-in INSIDE the server when no token file
    exists, writes tokens without 0600, and refreshes only after expiry. Every
    github_copilot transform (chat, messages, responses, embedding) reaches the
    credential through get_access_token / get_api_key / get_api_base, so
    patching those class methods covers all of them, whichever instance or
    worker built the config. Signed out, they raise litellm's own
    GetAPIKeyError / GetAccessTokenError (status 401) naming the fix; the chat
    path (litellm/main.py, the github_copilot branch, which calls
    Authenticator().get_api_key() before the request) and the messages,
    responses and embedding transforms turn that into an AuthenticationError.
    An upstream 401 drops the cached Copilot token (get_error_class wrap for
    the httpx-based transforms, a failure callback for the OpenAI-SDK chat
    path) and the next attempt re-exchanges. Idempotent.

    `config_classes` and `callbacks` default to litellm's real Copilot configs
    and litellm.callbacks; tests pass [] to keep a fake run off them.
    """
    if authenticator_class is None:
        try:
            from litellm.llms.github_copilot.authenticator import Authenticator
            authenticator_class = Authenticator
        except Exception:
            return
    if errors is None:
        from litellm.llms.github_copilot import common_utils as errors
    if config_classes is None:
        config_classes = []
        for mod, name in (("litellm.llms.github_copilot.chat.transformation", "GithubCopilotConfig"),
                          ("litellm.llms.github_copilot.messages.transformation",
                           "GithubCopilotAnthropicMessagesConfig"),
                          ("litellm.llms.github_copilot.responses.transformation",
                           "GithubCopilotResponsesAPIConfig"),
                          ("litellm.llms.github_copilot.embedding.transformation",
                           "GithubCopilotEmbeddingConfig")):
            try:
                import importlib
                cls = getattr(importlib.import_module(mod), name, None)
            except Exception:
                cls = None
            if cls is not None:
                config_classes.append(cls)

    from functools import wraps

    for cls in config_classes:
        original = getattr(cls, "get_error_class", None)
        if original is None or getattr(original, "_ferry_copilot", False):
            continue

        def make(orig):
            @wraps(orig)
            def get_error_class(self, error_message, status_code, headers):
                # This hook does not see which token the request carried, so
                # it drops whatever is cached: a late 401 here can cost one
                # extra exchange, never a wrong answer. The chat path's
                # failure callback below does match the token.
                if status_code == 401:
                    try:
                        _copilot_engine().invalidate()
                    except Exception:
                        pass
                return orig(self, error_message, status_code, headers)
            get_error_class._ferry_copilot = True
            return get_error_class

        cls.get_error_class = make(original)

    # Chat completions go through the OpenAI SDK (litellm/main.py, the
    # github_copilot branch before openai_chat_completions.completion), which
    # never calls get_error_class, so an upstream 401 there is seen only by
    # litellm's failure callbacks. Register one (once) that drops the token.
    _install_copilot_401_callback(callbacks)

    # The chat config resolves the key inside _get_openai_compatible_provider_info,
    # which litellm.get_llm_provider() calls when the Router CREATES a deployment
    # (router.py _create_deployment) and on many request paths only to infer the
    # provider. Raising there drops the lane at startup until a reload, so a
    # signed-out host returns key None there. The request itself is refused
    # by main.py's own Authenticator().get_api_key() call (the default path)
    # or, behind EXPERIMENTAL_OPENAI_BASE_LLM_HTTP_HANDLER, by the
    # validate_environment wrapper below (stock litellm swallows
    # GetAPIKeyError there and would send an unauthenticated request).
    for cls in config_classes:
        if not hasattr(cls, "_get_openai_compatible_provider_info"):
            continue
        if getattr(cls._get_openai_compatible_provider_info, "_ferry_copilot", False):
            continue

        def provider_info(self, model, api_base, api_key, custom_llm_provider):
            base = (api_base or self.authenticator.get_api_base()
                    or os.environ.get("GITHUB_COPILOT_API_BASE") or "https://api.githubcopilot.com")
            try:
                key = self.authenticator.get_api_key()
            except errors.GetAPIKeyError:
                key = None
            return base, key, custom_llm_provider

        def make_validate(orig):
            @wraps(orig)
            def validate_environment(self, headers, model, messages, optional_params,
                                     litellm_params, api_key=None, api_base=None):
                try:
                    self.authenticator.get_api_key()
                except errors.GetAPIKeyError as e:
                    raise _copilot_auth_exception(e, model)
                return orig(self, headers, model, messages, optional_params, litellm_params,
                            api_key=api_key, api_base=api_base)
            validate_environment._ferry_copilot = True
            return validate_environment

        provider_info._ferry_copilot = True
        cls._get_openai_compatible_provider_info = provider_info
        cls.validate_environment = make_validate(cls.validate_environment)

    if getattr(authenticator_class.get_api_key, "_ferry_copilot", False):
        return

    def no_token_dir(self):
        return None

    def get_access_token(self):
        engine = _copilot_engine()
        token = engine.read_github_token()
        if not token:
            raise errors.GetAccessTokenError(
                message="GitHub Copilot is not signed in on this host; " + engine.LOGIN_HINT,
                status_code=401)
        return token

    def get_api_key(self):
        engine = _copilot_engine()
        try:
            return engine.ensure_copilot_token()["token"]
        except engine.NotSignedIn as e:
            raise errors.GetAPIKeyError(message=str(e), status_code=401)
        except engine.CopilotAuthError as e:
            raise errors.GetAPIKeyError(message=str(e), status_code=e.status or 503)
        except OSError as e:
            # Token dir removed mid-call, disk full, permissions: a clean 503,
            # never a raw traceback out of get_llm_provider at startup.
            raise errors.GetAPIKeyError(
                message="GitHub Copilot token store unusable: %s" % e.__class__.__name__,
                status_code=503)

    def get_api_base(self):
        engine = _copilot_engine()
        if os.environ.get("FERRY_COPILOT_API_BASE"):
            return engine.copilot_api_base()
        if engine.read_github_token() is None:
            return None
        if engine.cached_copilot_token() is None:
            # The API host comes from the exchange (business and enterprise
            # plans differ); fetch it now rather than fall back to the
            # individual-plan host. Errors surface from get_api_key.
            try:
                engine.ensure_copilot_token()
            except Exception:
                pass
        return engine.copilot_api_base()

    def login(self):
        engine = _copilot_engine()
        raise errors.GetAccessTokenError(
            message="ferry never signs in from the server; " + engine.LOGIN_HINT, status_code=401)

    for name, fn in (("_ensure_token_dir", no_token_dir), ("get_access_token", get_access_token),
                     ("get_api_key", get_api_key), ("get_api_base", get_api_base), ("_login", login)):
        fn._ferry_copilot = True
        setattr(authenticator_class, name, fn)


def install_chatgpt_system_compat(config_class=None):
    """Preserve system prompts as developer messages on ChatGPT Responses.

    LiteLLM's Anthropic bridge emits system-role input items for block-list
    system prompts (as sent by Claude Code). The ChatGPT subscription endpoint
    rejects that role. Patch only its final provider transformation, after
    routing/fallback selection, so other providers retain their own semantics.
    Copy changed items: requests may be reused by a retry or another provider.
    """
    if config_class is None:
        try:
            from litellm.llms.chatgpt.responses.transformation import ChatGPTResponsesAPIConfig
            config_class = ChatGPTResponsesAPIConfig
        except Exception:
            return
    original = config_class.transform_responses_api_request
    if getattr(original, "_ferry_system_compat", False):
        return

    from functools import wraps

    @wraps(original)
    def transform(self, *args, **kwargs):
        request = original(self, *args, **kwargs)
        items = request.get("input")
        if isinstance(items, list):
            request = dict(request)
            request["input"] = [
                dict(item, role="developer")
                if isinstance(item, dict) and item.get("role") == "system"
                and item.get("type", "message") == "message" else item
                for item in items
            ]
        return request

    transform._ferry_system_compat = True
    config_class.transform_responses_api_request = transform


# Codex CLI sends /v1/responses with tools of type function, namespace,
# tool_search and web_search. z.ai (the `zai/` deployments behind the
# international lanes) rejects tool_search:
#
#   400 litellm.BadRequestError: ZaiException - tools[18].type:type is illegal
#
# so every Codex call to a zai primary failed over to OpenRouter. Stripping it at
# the front door would also remove it from OpenRouter/ChatGPT hops, which accept
# it, so it is stripped per deployment: litellm's
# CustomLogger.async_pre_call_deployment_hook runs after the router has picked
# the deployment and before the provider call (litellm/utils.py
# async_pre_call_deployment_hook, called from the client wrapper), once per
# fallback hop. Copy, never mutate: the same request may be retried on a hop
# that needs tool_search.
#
# litellm's own anthropic adapter (Kimi K3, `anthropic/k3`, behind
# domestic.heavy) refuses it before any network call, so every Codex heavy call
# there failed over to GLM too:
#
#   litellm.APIConnectionError: Unsupported tool type: tool_search
#   (litellm/llms/anthropic/chat/transformation.py)
_TOOL_SEARCH_REJECTORS = ("zai", "anthropic")


def _is_zai_deployment(kwargs) -> bool:
    model = kwargs.get("model")
    if isinstance(model, str) and model.split("/", 1)[0] in _TOOL_SEARCH_REJECTORS \
            and "/" in model:
        return True
    return kwargs.get("custom_llm_provider") in _TOOL_SEARCH_REJECTORS


def strip_tool_search_for_zai(kwargs):
    """Return kwargs minus tool_search tools for a zai or anthropic deployment, else None.

    None means "leave the request alone" (non-zai, no tools, malformed tools,
    nothing to strip, or any error): fail open.
    """
    try:
        if not isinstance(kwargs, dict) or not _is_zai_deployment(kwargs):
            return None
        tools = kwargs.get("tools")
        if not isinstance(tools, list):
            return None
        kept = [t for t in tools
                if not (isinstance(t, dict) and t.get("type") == "tool_search")]
        if len(kept) == len(tools):
            return None
        out = dict(kwargs)
        out["tools"] = kept
        return out
    except Exception:
        return None


_ZAI_TOOL_COMPAT_LOGGER = None


def install_zai_tool_compat(callbacks=None, logger_base=None):
    """Register the per-deployment tool_search stripper. Idempotent.

    `callbacks` defaults to litellm.callbacks; `logger_base` to
    litellm.integrations.custom_logger.CustomLogger (both injectable for tests).
    Returns True when a hook is registered (now or earlier).
    """
    global _ZAI_TOOL_COMPAT_LOGGER
    try:
        if callbacks is None:
            import litellm
            callbacks = litellm.callbacks
        if logger_base is None:
            from litellm.integrations.custom_logger import CustomLogger
            logger_base = CustomLogger
        if any(getattr(c, "_ferry_zai_tool_compat", False) for c in callbacks):
            return True

        class ZaiToolCompat(logger_base):
            _ferry_zai_tool_compat = True

            async def async_pre_call_deployment_hook(self, kwargs, call_type):
                return strip_tool_search_for_zai(kwargs)

        hook = ZaiToolCompat()
        callbacks.append(hook)
        _ZAI_TOOL_COMPAT_LOGGER = hook
        return True
    except Exception as exc:
        print(f"ferry: zai tool compat hook not installed: {exc}", file=sys.stderr)
        return False


def _fleet_guard():
    return _front_sibling("ferry_fleet_guard")


def startup_fleet_policy_problems(config_path):
    """Violations of the domestic-fleet policy in the route config at `config_path`.

    Returns (problems, error): `error` is a message when the file cannot be read
    or parsed (the caller decides; an empty path means no config, nothing to
    check). Same denylist and closure as the zsh pre-launch check.
    """
    if not config_path:
        return [], None
    guard = _fleet_guard()
    try:
        import yaml
        with open(config_path) as fh:
            config = yaml.safe_load(fh)
    except Exception as exc:
        return [], "cannot read route config %s: %s" % (config_path, exc)
    if not isinstance(config, dict):
        return [], "route config %s is not a YAML mapping" % config_path
    return guard.check(config), None


def enforce_startup_fleet_policy(config_path, stderr=None):
    """Refuse to start (SystemExit 1) when the config breaks the fleet policy.

    Covers launches that skip the zsh pre-launch check (uvicorn straight at
    ferry_front:build_app, an unwrapped systemd/launchd unit). An unreadable
    config is NOT refused here: litellm reports that itself.
    """
    stderr = sys.stderr if stderr is None else stderr
    problems, error = startup_fleet_policy_problems(config_path)
    if error:
        print("ferry: fleet policy not checked: %s" % error, file=stderr)
        return
    if problems:
        print(_fleet_guard().violation_report(config_path, problems), file=stderr)
        raise SystemExit(1)


def _hook_request_restriction(kwargs):
    """(restricted, reason) for the request a deployment hook is looking at.

    litellm's Router puts the group under kwargs["metadata"]["model_group"] and
    passes the caller's own metadata keys through the same dict, so the marker
    `ferry_domestic_only` and the group are read from there (litellm_metadata is
    the proxy's alias for the same thing).
    """
    guard = _fleet_guard()
    for key in ("metadata", "litellm_metadata"):
        md = kwargs.get(key)
        if not isinstance(md, dict):
            continue
        if md.get("ferry_domestic_only") is True:
            return True, "request is marked ferry_domestic_only"
        group = md.get("model_group")
        if isinstance(group, str) and guard.fleet_of(group) in guard.RESTRICTED_FLEETS:
            return True, "model group %s is a restricted fleet" % group
    return False, None


def fleet_policy_violation(kwargs):
    """Message when this request is restricted AND the chosen deployment is Chinese.

    Restricted requests fail CLOSED: params that cannot be read are a violation.
    Unrestricted requests fail open on any error.
    """
    try:
        restricted, why = _hook_request_restriction(kwargs)
    except Exception:
        return None
    if not restricted:
        return None
    try:
        guard = _fleet_guard()
        params = {"model": kwargs.get("model"), "api_base": kwargs.get("api_base"),
                  "custom_llm_provider": kwargs.get("custom_llm_provider")}
        mi = kwargs.get("model_info")
        if isinstance(mi, dict) and mi.get("base_model"):
            params["base_model"] = mi["base_model"]
        if not isinstance(kwargs.get("model"), str):
            return "%s, but the chosen deployment's params are unreadable" % why
        bad = guard.deployment_violation(params)
    except Exception as exc:
        return "%s, but the deployment check failed: %s" % (why, exc)
    if bad:
        return "%s and the chosen deployment is a Chinese model (%s)" % (why, bad)
    return None


def _fleet_policy_error(message, model):
    """A litellm 403 the Router will not retry, falling back is still re-checked per hop."""
    import httpx
    import litellm
    resp = httpx.Response(403, request=httpx.Request("POST", "https://ferry.invalid/fleet-policy"))
    return litellm.PermissionDeniedError(
        message="ferry fleet policy: " + message, llm_provider="ferry", model=str(model),
        response=resp)


_FLEET_POLICY_LOGGER = None


def install_fleet_policy_hook(callbacks=None, logger_base=None):
    """Register the per-deployment fleet-policy gate. Idempotent.

    Runs in litellm's async_pre_call_deployment_hook, after the router has picked
    a deployment and before the provider call, so it also covers deployments added
    or swapped at runtime. Raises litellm.PermissionDeniedError to block.
    Injectable args mirror install_zai_tool_compat.
    """
    global _FLEET_POLICY_LOGGER
    try:
        if callbacks is None:
            import litellm
            callbacks = litellm.callbacks
        if logger_base is None:
            from litellm.integrations.custom_logger import CustomLogger
            logger_base = CustomLogger
        if any(getattr(c, "_ferry_fleet_policy", False) for c in callbacks):
            return True

        class FleetPolicy(logger_base):
            _ferry_fleet_policy = True

            async def async_pre_call_deployment_hook(self, kwargs, call_type):
                msg = fleet_policy_violation(kwargs)
                if msg:
                    raise _fleet_policy_error(msg, kwargs.get("model"))
                return None

        hook = FleetPolicy()
        callbacks.insert(0, hook)
        _FLEET_POLICY_LOGGER = hook
        return True
    except Exception as exc:
        print(f"ferry: fleet policy hook not installed: {exc}", file=sys.stderr)
        return False


# litellm's ChatGPT (subscription) provider does not send the client's system
# prompt first. It PREPENDS its own, and that prompt tells the model it is Codex
# running inside the Codex CLI:
#
#   litellm/llms/chatgpt/common_utils.py:25-42   CHATGPT_DEFAULT_INSTRUCTIONS
#   litellm/llms/chatgpt/common_utils.py:249     get_chatgpt_default_instructions()
#   litellm/llms/chatgpt/responses/transformation.py:76-82  prepends it
#
# The chat-completions bridge folds the caller's system message into the same
# `instructions` field, so an OpenCode or Claude Code prompt lands AFTER that
# block, arguing with it. One of its clauses is actively harmful on a shared
# host: "you might notice unexpected changes that you didn't make. If this
# happens, STOP IMMEDIATELY" — which is what a second agent editing a file in
# the same repo looks like, so the lane abandons the task mid-run.
#
# litellm reads the override PER REQUEST via os.getenv, so setting the env var
# once before the workers spawn is enough; an EMPTY string is not an override
# (`or` falls back to the Codex block), hence the non-blank checks below.
CHATGPT_INSTRUCTIONS_ENV = "CHATGPT_DEFAULT_INSTRUCTIONS"
FERRY_CHATGPT_INSTRUCTIONS_ENV = "FERRY_CHATGPT_INSTRUCTIONS"
SHIPPED_CHATGPT_INSTRUCTIONS = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "chatgpt-instructions.txt")


def user_chatgpt_instructions_path(home=None) -> str:
    """Where an operator drops their own replacement prompt.

    `home` exists so the tests can point the lookup at a tempdir instead of the
    real ~; production always resolves it through expanduser.
    """
    base = os.path.expanduser("~") if home is None else home
    return os.path.join(base, ".config", "ferry", "chatgpt-instructions.txt")


def _warn_chatgpt_instructions(message: str) -> None:
    """One line to stderr, never fatal — a prompt override is not worth an outage."""
    try:
        sys.stderr.write(message if message.endswith("\n") else message + "\n")
        sys.stderr.flush()
    except Exception:
        pass


def _read_chatgpt_instructions(path: str):
    """The file's text, or None when it is missing, unreadable or blank.

    Trailing whitespace (which includes the file's final newline) is stripped:
    the value goes into an env var that is concatenated ahead of the client's
    own prompt, and a blank file must never become an empty override — that
    would silently restore litellm's Codex block.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
    except OSError:
        return None
    if not text.strip():
        return None
    return text.rstrip()


def resolve_chatgpt_instructions(env=None, home=None):
    """(text, label) for the ChatGPT instruction override. Pure: sets nothing.

    Precedence, first match wins:
      a. FERRY_CHATGPT_INSTRUCTIONS=off       -> keep litellm's Codex prompt
      b. CHATGPT_DEFAULT_INSTRUCTIONS already set -> the operator wins outright
      c. FERRY_CHATGPT_INSTRUCTIONS=<path>    -> that file
      d. ~/.config/ferry/chatgpt-instructions.txt
      e. front/chatgpt-instructions.txt       -> ferry's shipped default
      f. nothing readable                     -> keep litellm's Codex prompt

    (b) before (c) on purpose: an operator who exported the real litellm
    variable has already said exactly what they want, and ferry overwriting it
    would be the same silent hijack this whole function exists to undo.
    """
    env = os.environ if env is None else env

    override = (env.get(FERRY_CHATGPT_INSTRUCTIONS_ENV) or "").strip()
    if override.lower() == "off":
        return (None, "off: litellm's built-in Codex prompt")

    if (env.get(CHATGPT_INSTRUCTIONS_ENV) or "").strip():
        return (None, "operator env %s" % CHATGPT_INSTRUCTIONS_ENV)

    if override:
        path = os.path.expanduser(override)
        text = _read_chatgpt_instructions(path)
        if text is not None:
            return (text, "file %s" % path)
        _warn_chatgpt_instructions(
            "ferry_front: %s=%s is unreadable or blank; falling back"
            % (FERRY_CHATGPT_INSTRUCTIONS_ENV, path))

    user = user_chatgpt_instructions_path(home)
    text = _read_chatgpt_instructions(user)
    if text is not None:
        return (text, "file %s" % user)

    text = _read_chatgpt_instructions(SHIPPED_CHATGPT_INSTRUCTIONS)
    if text is not None:
        return (text, "ferry default (front/chatgpt-instructions.txt)")

    _warn_chatgpt_instructions(
        "ferry_front: no ChatGPT instruction override readable (%s); litellm's "
        "built-in Codex prompt stays in front of every client prompt"
        % SHIPPED_CHATGPT_INSTRUCTIONS)
    return (None, "unavailable: litellm's built-in Codex prompt")


def apply_chatgpt_instructions(env=None, home=None) -> str:
    """Export the resolved override and return the label describing its source.

    Idempotent: a second call sees the value this one exported, takes branch (b)
    of the resolver, and leaves the environment exactly as it is. That is why
    main() prints the label and build_app() does not — the worker's repeat call
    would only report "operator env", which is ferry's own export.
    """
    env = os.environ if env is None else env
    text, label = resolve_chatgpt_instructions(env, home)
    if text is not None:
        env[CHATGPT_INSTRUCTIONS_ENV] = text
    return label


def build_app(litellm_app=None):
    """Import litellm's proxy app and wrap it. Used as the uvicorn app factory.

    litellm resolves its own config from CONFIG_FILE_PATH, so importing its app
    here is the same startup the `litellm` CLI performs — this module adds the
    wrapper and the ChatGPT system-role compatibility hook.
    """
    # Idempotent, and silent here: main() already exported and logged this, but
    # a factory-only launch (uvicorn pointed straight at ferry_front:build_app)
    # never runs main(), and a worker without it serves the Codex prompt.
    apply_chatgpt_instructions()
    # Refuse a config whose domestic fleet reaches a Chinese model, whatever
    # launched us (the zsh pre-launch check is only one entry point).
    enforce_startup_fleet_policy(os.environ.get("CONFIG_FILE_PATH", ""))

    if litellm_app is None:
        from litellm.proxy.proxy_server import app as litellm_app

    install_chatgpt_system_compat()
    install_copilot_auth_hook()
    install_zai_tool_compat()
    install_fleet_policy_hook()
    install_gemini_stream_usage_hook()
    if tap_enabled():
        install_reasoning_usage_hook()

    config_path = os.environ.get("CONFIG_FILE_PATH", "")
    public = _public_lane_names(config_path)
    fleets = discover_fleets(config_path)
    log_fleet_gaps(fleets)
    log_fleet_public_gap(fleets, public)
    # Fleet resolution is optional; request schema repair remains active.
    state = FleetState(fleet_state_path(config_path), fleets) if fleets else None
    _load_state_or_die(state)
    if not should_wrap(public):
        # Nothing to do — behave exactly like plain litellm.
        return litellm_app
    return LaneCatalogueFilter(litellm_app, public, fleets=fleets, state=state,
                               messages_lanes=messages_dialect_lanes(config_path))


def _prepare_multiproc_metrics(port: int) -> None:
    """Point prometheus_client at a fresh multiprocess dir when workers > 1.

    litellm's /metrics serves a MultiProcessCollector when (and only when)
    PROMETHEUS_MULTIPROC_DIR is set (litellm/integrations/prometheus.py,
    _mount_metrics_endpoint, verified 1.97.0). Without it, N workers each
    answer a scrape with their OWN private counters — VictoriaMetrics would
    sample one worker at random and the litellm_* dashboards would
    undercount by ~1/N with counter values flapping between scrapes.

    The dir must be EMPTY at start: stale .db files from a previous run make
    dead series resurface. Cleared here, before uvicorn spawns workers.
    """
    import shutil
    import tempfile

    d = os.environ.get("PROMETHEUS_MULTIPROC_DIR") or os.path.join(
        tempfile.gettempdir(), f"ferry-prom-multiproc-{port}"
    )
    shutil.rmtree(d, ignore_errors=True)
    os.makedirs(d, exist_ok=True)
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = d


# litellm features that need a package `ferry install` leaves out (see
# litellm-overrides.txt): the module, what to install, and what is lost without it.
_BILLING_CALLBACKS = ("cloudzero", "focus", "mavvrik", "vantage")


# Audio models by name, for lanes that set no `mode`. The gpt-4o ones are priced
# by token, so they need no audio length.
_AUDIO_MODEL = re.compile(r"whisper|(?<![a-z])(tran)?scribe|voxtral-mini-(2602|transcribe)")
_AUDIO_BY_TOKEN = re.compile(r"gpt-4o[\w-]*-transcribe")


def _merged_config(config_path: str) -> dict:
    """The config with its `include:` files merged the way litellm does it:
    an included list extends the main one, anything else replaces it."""
    import yaml

    def load(path):
        try:
            with open(path, encoding="utf-8") as handle:
                doc = yaml.safe_load(handle)
        except (OSError, ValueError, yaml.YAMLError):
            return {}
        return doc if isinstance(doc, dict) else {}

    config = load(config_path)
    include = config.pop("include", None)
    for name in include if isinstance(include, list) else []:
        for key, value in load(os.path.join(os.path.dirname(config_path), str(name))).items():
            if isinstance(value, list) and isinstance(config.get(key), list):
                config[key] = config[key] + value
            else:
                config[key] = value
    return config


def missing_package_lines(config_path: str, env=None, have=None) -> list:
    """One line per turned-on litellm feature whose package is not installed.

    Without this, a billing export fails later with a bare ImportError and an
    audio lane quietly loses its cost. Never raises: it only informs.
    """
    env = os.environ if env is None else env
    have = have or (lambda module: importlib.util.find_spec(module) is not None)

    def part(doc, key):
        value = doc.get(key) if isinstance(doc, dict) else None
        return value if isinstance(value, dict) else {}

    try:
        config, callbacks, audio = _merged_config(config_path), set(), False
        for key in ("callbacks", "success_callback", "failure_callback"):
            value = part(config, "litellm_settings").get(key)
            callbacks.update(v for v in (value if isinstance(value, list) else [value])
                             if isinstance(v, str))
        inherited = env.get("LITELLM_ENABLE_PYROSCOPE", "")
        profiler = part(config, "environment_variables").get("LITELLM_ENABLE_PYROSCOPE", inherited)
        if str(profiler).startswith("os.environ/"):
            profiler = env.get(str(profiler)[len("os.environ/"):], inherited)
        rows = config.get("model_list")
        for row in rows if isinstance(rows, list) else []:
            model = str(part(row, "litellm_params").get("model"))
            mode = part(row, "model_info").get("mode")
            if not _AUDIO_BY_TOKEN.search(model) and (
                    mode == "audio_transcription" or (not mode and _AUDIO_MODEL.search(model))):
                audio = True
        wants = [("polars", "polars>=1.38.1,<2", "the %s billing export will fail" % name)
                 for name in _BILLING_CALLBACKS if name in callbacks]
        if audio:
            wants.append(("soundfile", "soundfile>=0.12.1,<1",
                          "audio lanes answer, but a cost priced by audio length may not be counted"))
        if str(profiler).strip().lower() == "true":
            wants.append(("pyroscope", "pyroscope-io>=0.8.16,<1", "Pyroscope profiling will not run"))
        return ["[front] %s: ferry leaves out the package it needs. To add it: "
                "uv pip install --python '%s' '%s' and restart (again after each `ferry install`)"
                % (lost, sys.executable, spec)
                for module, spec, lost in wants if not have(module)]
    except Exception:
        return []


def main(argv: list[str] | None = None) -> int:
    """Serve litellm's proxy with the catalogue filtered.

    Deliberately accepts the same three flags ferry passes to the `litellm`
    CLI, in the same shape, so `pgrep -f '--port N'` still finds this process
    and `ferry down` keeps working. `--workers` mirrors the `litellm` CLI's
    `--num_workers`: litellm's own benchmark guidance is workers = CPU count
    (2 -> 4 instances halved median latency, P95 630ms -> 150ms), but on a LAN
    host a small pool is plenty — the default stays 1 unless ferry passes more.

    Multi-worker state is per-process: cooldowns and usage-based-routing
    counters live in each worker, which for one host is an acceptable blur.
    The event tap's NDJSON appends stay line-atomic across writers; rotation
    is already best-effort.
    """
    import argparse

    parser = argparse.ArgumentParser(prog="ferry_front.py")
    parser.add_argument("--config", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args(argv)

    os.environ["CONFIG_FILE_PATH"] = args.config
    # Fail here, once, with a clean exit status, before any worker spawns.
    enforce_startup_fleet_policy(args.config)
    # Before uvicorn: spawned workers snapshot os.environ at spawn time, and
    # litellm's ChatGPT provider reads CHATGPT_DEFAULT_INSTRUCTIONS per request
    # inside those workers. Logged so the launch log says which prompt is live.
    print("[front] chatgpt instructions: %s" % apply_chatgpt_instructions())
    for line in missing_package_lines(args.config):
        print(line, flush=True)
    if args.workers > 1:
        _prepare_multiproc_metrics(args.port)

    import uvicorn

    uvicorn.run(
        "ferry_front:build_app",
        factory=True,
        host=args.host,
        port=args.port,
        workers=max(1, args.workers),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

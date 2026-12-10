"""GitHub Copilot subscription: ferry's token engine (#15).

WHAT THIS IS

The auth half of ferry's Copilot provider. litellm (1.99) already ships a
`github_copilot` provider whose wire layer (OpenAI chat, Anthropic
/v1/messages passthrough, Responses, copilot-api's request headers) ferry
reuses as is: a lane is just `model: github_copilot/<id>`. What ferry replaces
is litellm's Authenticator, through install_copilot_auth_hook() in
front/ferry_front.py, because the stock one:

  * starts a device-code sign-in INSIDE the serving process when no token file
    exists (it prints a code to the server log and blocks a worker for up to
    3 x 60s), which no server should do;
  * writes the long-lived GitHub token without 0600 and outside ferry's dir;
  * refreshes the Copilot token only after it has expired, and never after the
    upstream rejects it early.

The protocol is the one the MIT-licensed copilot-api project and every
Copilot editor client use (reimplemented here, no code copied):

  1. Device-code OAuth (RFC 8628) against github.com with the Copilot editor
     app's client id and scope read:user -> a long-lived GitHub token.
  2. GET api.github.com/copilot_internal/v2/token with `authorization: token
     <github token>` -> a short-lived Copilot token (~25 min) plus
     `refresh_in`, `expires_at` and `endpoints.api` (the tenant's API base).
  3. Chat calls go to <endpoints.api> with `Authorization: Bearer <copilot
     token>` and editor headers. litellm builds those; this module builds the
     same set only for its own GET /models.

FILES (dir FERRY_COPILOT_DIR, default ~/.config/ferry/copilot, mode 0700)

  github-token         the GitHub OAuth token, 0600, one line
  account.json         {login, source, saved_at}: no secret
  copilot-token.json   the exchanged token + fetched_at/expires_at/refresh_in/
                       endpoints, 0600, rewritten atomically

Nothing here prints a token. status() returns derived fields only, and the CLI
prints only those. Endpoints are overridable for tests and GHE:
FERRY_COPILOT_GITHUB_URL (https://github.com), FERRY_COPILOT_GITHUB_API
(https://api.github.com), FERRY_COPILOT_API_BASE (else endpoints.api, else
https://api.githubcopilot.com).

CLI:  python3 ferry_copilot_auth.py login|import|status [--json]|refresh|
      models [--json] [--all]|logout
`login` is the ONLY entry point that starts a sign-in, and it runs in the
foreground of whoever typed it.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid

CLIENT_ID = "Iv1.b507a08c87ecfe98"   # the Copilot editor app every client uses
SCOPE = "read:user"
DEFAULT_GITHUB_URL = "https://github.com"
DEFAULT_GITHUB_API = "https://api.github.com"
DEFAULT_COPILOT_API = "https://api.githubcopilot.com"

# Editor identity, as copilot-api and litellm send it.
COPILOT_CHAT_VERSION = "0.26.7"
EDITOR_VERSION = "vscode/1.95.0"
EDITOR_PLUGIN_VERSION = "copilot-chat/" + COPILOT_CHAT_VERSION
USER_AGENT = "GitHubCopilotChat/" + COPILOT_CHAT_VERSION
API_VERSION = "2025-04-01"

# Refresh this many seconds before refresh_in / expires_at says to.
REFRESH_MARGIN = 60
HTTP_TIMEOUT = 20
# The token exchange runs inside the server's request path; keep it short.
# urllib applies it per socket operation (connect, each read), and a DNS
# lookup is not covered, so one exchange can take longer in a DNS outage.
EXCHANGE_TIMEOUT = 10
# When an exchange fails for a reason that is not GitHub refusing the sign-in
# (network, 5xx, 429), keep serving the cached Copilot token while it has at
# least this many seconds left: refresh starts minutes before expiry so a
# blip there costs nothing.
STALE_FLOOR = 30
# After a failed exchange, do not try again for this long: requests fail (or
# use the cached token) at once instead of each waiting on GitHub.
FAILURE_BACKOFF = 30

GITHUB_TOKEN_FILE = "github-token"
ACCOUNT_FILE = "account.json"
COPILOT_TOKEN_FILE = "copilot-token.json"
LOCK_FILE = ".lock"
LOGIN_HINT = "run `ferry auth-copilot login` (or `ferry auth-copilot import`)"


class NotSignedIn(Exception):
    """No GitHub token saved: someone has to sign in first."""


class CopilotAuthError(Exception):
    """GitHub or Copilot refused (status = HTTP status, 0 = no answer)."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


# --- paths and files ---------------------------------------------------------

def default_dir() -> str:
    return os.environ.get("FERRY_COPILOT_DIR") or os.path.expanduser("~/.config/ferry/copilot")


def _dir(d: str | None) -> str:
    return d or default_dir()


def _github_url() -> str:
    return (os.environ.get("FERRY_COPILOT_GITHUB_URL") or DEFAULT_GITHUB_URL).rstrip("/")


def _github_api() -> str:
    return (os.environ.get("FERRY_COPILOT_GITHUB_API") or DEFAULT_GITHUB_API).rstrip("/")


def _ensure_dir(d: str) -> None:
    # 0700 only on a dir this creates: a FERRY_COPILOT_DIR the user points at
    # an existing directory keeps its mode (the token files are 0600 anyway).
    if not os.path.isdir(d):
        os.makedirs(d, mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)


def _write_private(path: str, text: str) -> None:
    """Atomic write, 0600 from the first byte (mkstemp creates it 0600)."""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json(path: str) -> dict | None:
    try:
        with open(path) as f:
            doc = json.load(f)
        return doc if isinstance(doc, dict) else None
    except (OSError, ValueError):
        return None


class _Lock:
    """flock on <dir>/.lock so concurrent workers exchange once, not N times."""

    def __init__(self, d: str):
        self.path = os.path.join(d, LOCK_FILE)
        self.fd = None

    def __enter__(self):
        try:
            import fcntl
        except ImportError:   # not POSIX: no lock, same result, more exchanges
            return self
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        if self.fd is not None:
            import fcntl
            fcntl.flock(self.fd, fcntl.LOCK_UN)
            os.close(self.fd)
        return False


def read_github_token(d: str | None = None) -> str | None:
    try:
        with open(os.path.join(_dir(d), GITHUB_TOKEN_FILE)) as f:
            tok = f.read().strip()
        return tok or None
    except OSError:
        return None


def save_github_token(token: str, d: str | None = None, *, login: str | None = None,
                      source: str = "login") -> None:
    d = _dir(d)
    _ensure_dir(d)
    # Under the lock, so an exchange already running in a server worker cannot
    # write its (old account's) Copilot token back after this. The cache also
    # records which GitHub token it came from, so a stale one is never served.
    with _Lock(d):
        _write_private(os.path.join(d, GITHUB_TOKEN_FILE), token.strip() + "\n")
        _write_private(os.path.join(d, ACCOUNT_FILE), json.dumps(
            {"login": login, "source": source, "saved_at": int(time.time())}) + "\n")
        _unlink(os.path.join(d, COPILOT_TOKEN_FILE))
    _forget_failures(d)


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


def _gh_id(github_token: str) -> str:
    """A short one-way tag of the GitHub token, so the Copilot token cache can
    tell which sign-in it belongs to without holding the token itself."""
    return hashlib.sha256(github_token.encode()).hexdigest()[:16]


# --- HTTP --------------------------------------------------------------------

def _http(method: str, url: str, headers: dict, body: dict | None = None,
          timeout: float = HTTP_TIMEOUT) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        status = e.code
    except (urllib.error.URLError, OSError) as e:
        raise CopilotAuthError("cannot reach %s: %s" % (url.split("?")[0], e), 0)
    try:
        doc = json.loads(raw or b"{}")
    except ValueError:
        doc = {}
    return status, doc if isinstance(doc, dict) else {"data": doc}


def _github_headers(github_token: str | None = None) -> dict:
    h = {"accept": "application/json", "content-type": "application/json",
         "editor-version": EDITOR_VERSION, "editor-plugin-version": EDITOR_PLUGIN_VERSION,
         "user-agent": USER_AGENT, "x-github-api-version": API_VERSION}
    if github_token:
        h["authorization"] = "token " + github_token
    return h


def copilot_headers(copilot_token: str) -> dict:
    """Headers for a request to the Copilot API (what litellm also sends)."""
    return {"authorization": "Bearer " + copilot_token, "content-type": "application/json",
            "accept": "application/json",
            "copilot-integration-id": "vscode-chat", "editor-version": EDITOR_VERSION,
            "editor-plugin-version": EDITOR_PLUGIN_VERSION, "user-agent": USER_AGENT,
            "openai-intent": "conversation-panel", "x-github-api-version": API_VERSION,
            "x-request-id": str(uuid.uuid4())}


# --- sign-in -----------------------------------------------------------------

def _fetch_login(github_token: str) -> str | None:
    try:
        status, doc = _http("GET", _github_api() + "/user", _github_headers(github_token))
    except CopilotAuthError:
        return None
    return doc.get("login") if status == 200 else None


def device_login(d: str | None = None, *, out=None, sleep=time.sleep, now=time.time) -> str | None:
    """RFC 8628 device-code sign-in, in the caller's foreground. Returns the login.

    Prints the verification URL and the user code (both meant for a human; not
    secrets) to `out`, polls at the server's interval, adds 5s on slow_down,
    and gives up at expires_in. Saves the token only on success."""
    out = out or sys.stderr
    status, dc = _http("POST", _github_url() + "/login/device/code", _github_headers(),
                       {"client_id": CLIENT_ID, "scope": SCOPE})
    if status != 200 or not all(k in dc for k in ("device_code", "user_code", "verification_uri")):
        raise CopilotAuthError("GitHub refused the device-code request (HTTP %d)" % status, status)
    interval = int(dc.get("interval") or 5)
    deadline = now() + int(dc.get("expires_in") or 900)
    print("Open %s and enter the code %s" % (dc["verification_uri"], dc["user_code"]), file=out, flush=True)
    while now() < deadline:
        sleep(interval)
        status, tok = _http("POST", _github_url() + "/login/oauth/access_token", _github_headers(),
                            {"client_id": CLIENT_ID, "device_code": dc["device_code"],
                             "grant_type": "urn:ietf:params:oauth:grant-type:device_code"})
        if tok.get("access_token"):
            login = _fetch_login(tok["access_token"])
            save_github_token(tok["access_token"], d, login=login, source="device-code login")
            return login
        err = tok.get("error")
        if err == "authorization_pending":
            continue
        if err == "slow_down":
            interval += 5
            continue
        raise CopilotAuthError("sign-in did not finish: %s" % (err or "HTTP %d" % status), status)
    raise CopilotAuthError("sign-in timed out: the code was not entered in time", 0)


def _import_sources(home: str) -> list[str]:
    cfg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    return [
        os.path.join(cfg, "github-copilot", "apps.json"),    # VS Code / JetBrains / copilot.vim
        os.path.join(cfg, "github-copilot", "hosts.json"),   # older copilot.vim / neovim
        os.path.join(cfg, "litellm", "github_copilot", "access-token"),
        os.path.join(home, ".local", "share", "copilot-api", "github_token"),
    ]


def _token_from(path: str) -> tuple[str | None, str | None]:
    """(token, login) from one known client file, or (None, None)."""
    if path.endswith(".json"):
        doc = _read_json(path) or {}
        for key, entry in doc.items():
            if not isinstance(entry, dict) or not str(key).startswith("github.com"):
                continue
            if ":" in str(key) and not str(key).endswith(":" + CLIENT_ID):
                continue   # a token minted for another app cannot get a Copilot token
            tok = entry.get("oauth_token")
            if isinstance(tok, str) and tok.strip():
                return tok.strip(), entry.get("user")
        return None, None
    try:
        with open(path) as f:
            tok = f.read().strip()
        return (tok or None), None
    except OSError:
        return None, None


def import_token(d: str | None = None, *, home: str | None = None) -> str:
    """Reuse the GitHub token another Copilot client on this machine saved.

    Reads local files only. Returns the source path; raises NotSignedIn when
    no client has one."""
    home = home or os.path.expanduser("~")
    for path in _import_sources(home):
        tok, login = _token_from(path)
        if tok:
            save_github_token(tok, d, login=login, source=path)
            return path
    raise NotSignedIn("no Copilot sign-in found on this machine to import; run `ferry auth-copilot login`")


def logout(d: str | None = None) -> None:
    d = _dir(d)
    if not os.path.isdir(d):
        return
    # Under the lock (an in-flight exchange cannot write a token back after
    # this); .lock itself stays, since a worker may hold it right now.
    with _Lock(d):
        for name in (GITHUB_TOKEN_FILE, ACCOUNT_FILE, COPILOT_TOKEN_FILE):
            _unlink(os.path.join(d, name))
    _forget_failures(d)


# --- the Copilot token -------------------------------------------------------

def _due(info: dict | None, now: float) -> bool:
    if not info or not info.get("token"):
        return True
    fetched = float(info.get("fetched_at") or 0)
    refresh_in = float(info.get("refresh_in") or 0)
    expires = float(info.get("expires_at") or 0)
    if refresh_in > 0 and now >= fetched + refresh_in - REFRESH_MARGIN:
        return True
    return now >= expires - REFRESH_MARGIN


def _exchange(github_token: str) -> dict:
    status, doc = _http("GET", _github_api() + "/copilot_internal/v2/token", _github_headers(github_token),
                        timeout=EXCHANGE_TIMEOUT)
    if status == 200 and doc.get("token"):
        return doc
    if status == 401:
        raise CopilotAuthError("GitHub rejected the saved token (HTTP 401); " + LOGIN_HINT, 401)
    if status in (403, 404):
        raise CopilotAuthError("this GitHub account has no usable Copilot seat (HTTP %d)" % status, status)
    if status == 200:
        # A 200 with no token is GitHub misbehaving, not a sign-in problem.
        raise CopilotAuthError("Copilot token exchange returned no token", 502)
    raise CopilotAuthError("Copilot token exchange failed (HTTP %d)" % status, status)


# (dir, GitHub token tag) -> (retry_after, CopilotAuthError): the last failed
# exchange, per process. A new sign-in has a new tag, so it is tried at once.
# Server worker threads read and write it, so every access holds _FAILURES_LOCK.
_FAILURES: dict = {}
_FAILURES_LOCK = threading.Lock()


def _forget_failures(d: str) -> None:
    with _FAILURES_LOCK:
        for key in [k for k in _FAILURES if k[0] == d]:
            del _FAILURES[key]


def _backed_off(d: str, gh: str, info: dict | None, t: float) -> dict | None:
    """Inside the backoff after a failed exchange: the usable cached token
    (soft failure), else raise the remembered error. Outside it: None."""
    with _FAILURES_LOCK:
        failed = _FAILURES.get((d, _gh_id(gh)))
    if not failed or t >= failed[0]:
        return None
    if _soft_failure(failed[1]) and _still_usable(info, t):
        return info
    raise CopilotAuthError(str(failed[1]), failed[1].status)


def _still_usable(info: dict | None, now: float) -> bool:
    return bool(info and info.get("token") and now < float(info.get("expires_at") or 0) - STALE_FLOOR)


def _soft_failure(err: "CopilotAuthError") -> bool:
    """A failure that says nothing about the sign-in itself: GitHub was not
    reachable, overloaded or rate limiting. 401/403/404 are GitHub refusing it."""
    return err.status == 0 or err.status == 429 or err.status >= 500


def _cache_for(d: str, gh: str) -> dict | None:
    info = _read_json(os.path.join(d, COPILOT_TOKEN_FILE))
    if info and info.get("gh") == _gh_id(gh):
        return info
    return None   # missing, or cached for a GitHub token that is gone or replaced


def cached_copilot_token(d: str | None = None, *, now: float | None = None) -> dict | None:
    """The cached Copilot token if it is still usable; never touches the network."""
    d = _dir(d)
    gh = read_github_token(d)
    if not gh:
        return None
    info = _cache_for(d, gh)
    return info if _still_usable(info, time.time() if now is None else now) else None


def ensure_copilot_token(d: str | None = None, *, force: bool = False, now: float | None = None) -> dict:
    """A Copilot token that is good for at least REFRESH_MARGIN more seconds.

    Raises NotSignedIn (no network call) when nobody signed in, and
    CopilotAuthError when GitHub refuses the exchange. When the exchange
    fails softly (network, 5xx, 429) the cached token is returned while it has
    STALE_FLOOR seconds left, and for FAILURE_BACKOFF seconds after a failure
    no new exchange is tried."""
    d = _dir(d)
    path = os.path.join(d, COPILOT_TOKEN_FILE)
    t = time.time() if now is None else now
    gh = read_github_token(d)
    if not gh:
        raise NotSignedIn("GitHub Copilot is not signed in; " + LOGIN_HINT)
    info = _cache_for(d, gh)
    if not force and not _due(info, t):
        return info
    if not force:
        cached = _backed_off(d, gh, info, t)
        if cached is not None:
            return cached
    started = time.time()
    with _Lock(d):
        gh = read_github_token(d)   # logout or a new sign-in may have landed meanwhile
        if not gh:
            raise NotSignedIn("GitHub Copilot is not signed in; " + LOGIN_HINT)
        info = _cache_for(d, gh)    # another worker may have refreshed meanwhile
        if not force and not _due(info, t):
            return info
        if not force:
            # Requests that queued on the lock behind a failed exchange take
            # its result instead of each asking GitHub again in turn.
            cached = _backed_off(d, gh, info, t + (time.time() - started))
            if cached is not None:
                return cached
        try:
            doc = _exchange(gh)
        except CopilotAuthError as e:
            # Backoff counts from the failure, not from when this call began.
            with _FAILURES_LOCK:
                _FAILURES[(d, _gh_id(gh))] = (t + (time.time() - started) + FAILURE_BACKOFF, e)
            if not force and _soft_failure(e) and _still_usable(info, t):
                return info
            raise
        with _FAILURES_LOCK:
            _FAILURES.pop((d, _gh_id(gh)), None)
        fetched = int(time.time() if now is None else now)
        info = {"token": doc["token"], "fetched_at": fetched,
                "expires_at": int(doc.get("expires_at") or fetched + 1500),
                "refresh_in": int(doc.get("refresh_in") or 0),
                "endpoints": doc.get("endpoints") if isinstance(doc.get("endpoints"), dict) else {},
                "sku": doc.get("sku"), "chat_enabled": doc.get("chat_enabled"),
                "gh": _gh_id(gh)}
        _write_private(path, json.dumps(info) + "\n")
        return info


def invalidate(d: str | None = None, token: str | None = None) -> None:
    """Drop the cached Copilot token (the upstream said 401): next use re-exchanges.

    With `token`, only when the cache still holds that token: a late 401 for a
    request sent with an older token must not throw away a fresh one."""
    d = _dir(d)
    if not os.path.isdir(d):
        return
    with _Lock(d):
        path = os.path.join(d, COPILOT_TOKEN_FILE)
        if token is not None:
            info = _read_json(path) or {}
            if info.get("token") != token:
                return
        _unlink(path)


def copilot_api_base(d: str | None = None) -> str:
    env = os.environ.get("FERRY_COPILOT_API_BASE")
    if env:
        return env.rstrip("/")
    d = _dir(d)
    gh = read_github_token(d)
    info = (_cache_for(d, gh) if gh else None) or {}
    api = (info.get("endpoints") or {}).get("api")
    return (api or DEFAULT_COPILOT_API).rstrip("/")


def list_models(d: str | None = None, *, include_all: bool = False) -> list[dict]:
    """The models this seat can use, from GET <api>/models. Chat models only
    unless include_all."""
    info = ensure_copilot_token(d)
    status, doc = _http("GET", copilot_api_base(d) + "/models", copilot_headers(info["token"]))
    if status == 401:
        invalidate(d)
        info = ensure_copilot_token(d)
        status, doc = _http("GET", copilot_api_base(d) + "/models", copilot_headers(info["token"]))
    if status != 200:
        raise CopilotAuthError("Copilot model list failed (HTTP %d)" % status, status)
    models = [m for m in doc.get("data") or [] if isinstance(m, dict) and m.get("id")]
    if not include_all:
        models = [m for m in models if (m.get("capabilities") or {}).get("type", "chat") == "chat"]
    return models


def status(d: str | None = None, *, now: float | None = None) -> dict:
    """Derived sign-in state. Reads local files only; carries no secret."""
    d = _dir(d)
    t = time.time() if now is None else now
    acct = _read_json(os.path.join(d, ACCOUNT_FILE)) or {}
    gh = read_github_token(d)
    signed_in = gh is not None
    info = (_cache_for(d, gh) if gh else None) or {}
    expires = info.get("expires_at")
    return {
        "signed_in": signed_in,
        "dir": d,
        "login": acct.get("login") if signed_in else None,
        "source": acct.get("source") if signed_in else None,
        "copilot_token_expires_at": expires if signed_in else None,
        "copilot_token_valid": bool(signed_in and info.get("token") and expires and t < float(expires)),
        "sku": info.get("sku") if signed_in else None,
        "api_base": copilot_api_base(d) if signed_in else None,
    }


# --- CLI ---------------------------------------------------------------------

def _fmt_time(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return "?"


def status_line(st: dict) -> str:
    if not st["signed_in"]:
        return "GitHub Copilot: not signed in (%s)" % LOGIN_HINT
    who = st.get("login") or "unknown account"
    if st["copilot_token_valid"]:
        tok = "Copilot token valid until %s" % _fmt_time(st["copilot_token_expires_at"])
    else:
        tok = "Copilot token not fetched yet or expired; refreshed on the next request"
    return "GitHub Copilot: signed in as %s; %s" % (who, tok)


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(prog="ferry auth-copilot")
    p.add_argument("--dir", default=None, help="token dir (default %s)" % default_dir())
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login", help="device-code sign-in, in this terminal")
    sub.add_parser("import", help="reuse a sign-in another Copilot client saved here")
    s = sub.add_parser("status")
    s.add_argument("--json", action="store_true")
    sub.add_parser("refresh", help="exchange for a fresh Copilot token now")
    m = sub.add_parser("models")
    m.add_argument("--json", action="store_true")
    m.add_argument("--all", action="store_true", help="include embedding and other non-chat models")
    sub.add_parser("logout")
    a = p.parse_args(argv)
    d = _dir(a.dir)
    try:
        if a.cmd == "login":
            login = device_login(d)
            print("Signed in to GitHub Copilot as %s" % (login or "unknown account"))
            info = ensure_copilot_token(d, force=True)
            print("Copilot token valid until %s" % _fmt_time(info["expires_at"]))
        elif a.cmd == "import":
            src = import_token(d)
            print("Imported the GitHub sign-in from %s" % src)
            info = ensure_copilot_token(d, force=True)
            print("Copilot token valid until %s" % _fmt_time(info["expires_at"]))
        elif a.cmd == "status":
            st = status(d)
            print(json.dumps(st, indent=2) if a.json else status_line(st))
            if not st["signed_in"]:
                return 2
        elif a.cmd == "refresh":
            info = ensure_copilot_token(d, force=True)
            print("Copilot token refreshed; valid until %s" % _fmt_time(info["expires_at"]))
        elif a.cmd == "models":
            models = list_models(d, include_all=a.all)
            if a.json:
                print(json.dumps([{"id": x["id"], "name": x.get("name"), "vendor": x.get("vendor"),
                                   "type": (x.get("capabilities") or {}).get("type"),
                                   "preview": x.get("preview")} for x in models], indent=2))
            else:
                for x in models:
                    print("github_copilot/%-32s %s%s" % (x["id"], x.get("vendor") or "",
                                                       "  (preview)" if x.get("preview") else ""))
        elif a.cmd == "logout":
            logout(d)
            print("Signed out of GitHub Copilot (removed the tokens in %s)" % d)
    except NotSignedIn as e:
        print("Error: %s" % e, file=sys.stderr)
        return 2
    except CopilotAuthError as e:
        print("Error: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/bin/zsh
# host-reset.sh — bring the HOST back in sync with its own checkout: rebuild the
# CLI, re-link it, validate the route config, bounce the proxy, and re-apply the
# opencode takeover to the host's own configs.
#
#   ./host-reset.sh            # rebuild + re-link + proxy/share bounce  (seconds)
#   ./host-reset.sh --full     # ...and reload the GPU lanes             (minutes)
#
# The host counterpart of client-reset.sh, and deliberately NOT its mirror. A
# client resets by DOWNLOADING a newer CLI; the host has nothing to download —
# ~/.local/bin/ferry is a symlink into this checkout, so the host's staleness
# comes from `ferry` being out of sync with lib/, from a link that decayed into a
# stale COPY, or from a litellm.yaml edit the running proxy never picked up.
#
# Deliberately NOT a bootstrap: no `uv tool install`, no model downloads, no
# ~/.zshrc. Run host-bootstrap.sh (or `ferry install`) if dependencies are what
# is missing.

set -eu

APP_DIR="${0:A:h}"
cd "$APP_DIR"

FULL=0
DO_PULL=1
PORT="${FERRY_PORT:-8090}"
SHARE_PORT="${FERRY_SHARE_PORT:-8095}"
RELAY_PORT="${FERRY_RELAY_PORT:-8098}"
# One MLX server on 8092 fronts both local-orch and local-sub (8093 retired in v1.55.0).
LOCAL_ORCH_PORT=8092
ROUTE_CONFIG="$HOME/.config/ferry/litellm.yaml"
SECRETS="$HOME/.config/ferry/secrets.env"
FERRY_BIN="$APP_DIR/ferry"

usage() {
  cat <<EOF
Usage: ./host-reset.sh [options]

  --full        Also bounce the local GPU lanes (ferry down && ferry up).
                Reloads ~16GB of weights: minutes, and drops in-flight work.
                The local lanes are OPT-IN: they come back only if FERRY_LOCAL=1
                (shell or ~/.config/ferry/secrets.env) or they were running
                when the reset started. Otherwise --full is a clean cloud-only
                `ferry down && ferry up` and nothing local starts.
                Without --full the MLX lanes are left running untouched and only
                litellm + the share server restart.
  --no-pull     Skip the git fast-forward. Use offline, or to reset onto the
                working tree exactly as it stands.
  --port <n>    Endpoint port (default $PORT).
  --help        This message.
EOF
  exit 0
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --full)     FULL=1; shift ;;
    --no-pull)  DO_PULL=0; shift ;;
    --port)     PORT="$2"; shift 2 ;;
    --help|-h)  usage ;;
    *) echo "Unknown option: $1"; usage ;;
  esac
done

say()  { echo "$@"; }

# Local GPU lanes are opt-in. Same rule ferry applies (_ferry_local_enabled in
# lib/ferry-serve.zsh): FERRY_LOCAL must be exactly 1, and ferry sources
# secrets.env AFTER the shell, so a FERRY_LOCAL line there wins. Read it with a
# dumb grep here — never source the file.
local_opted_in() {
  local v="${FERRY_LOCAL:-}" line
  if [[ -f "$SECRETS" ]]; then
    line="$(grep -E '^[[:space:]]*(export[[:space:]]+)?FERRY_LOCAL=' "$SECRETS" 2>/dev/null | tail -1)"
    if [[ -n "$line" ]]; then
      v="$(print -r -- "${line#*=}" | tr -d "\"'[:space:]")"
    fi
  fi
  [[ "$v" == "1" ]]
}

# Is any MLX lane listening right now? Same probe the verifier uses (a plain
# TCP connect on the lane's loopback port). 8093 and 8100 are the retired
# local-sub and local-schematron ports: a v1.54.0 stack still running there
# counts, so the upgrade restarts it onto the one Inkling server.
local_lanes_running() {
  local p
  for p in "$LOCAL_ORCH_PORT" 8093 8100; do
    lsof -nP -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1 && return 0
  done
  return 1
}
ok()   { echo "    \033[1;32m$*\033[0m"; }
warn() { echo "    \033[1;33m$*\033[0m"; }
die()  { echo "    \033[1;31mError: $*\033[0m" >&2; exit 1; }

# _seed_master_key — generate LITELLM_MASTER_KEY when the live route config
# gates the front door on it and no key is reachable. v1.22.0's template sets
# general_settings.master_key: os.environ/LITELLM_MASTER_KEY, and the validator
# below refuses to restart while a referenced var is unset — so the first reset
# after adopting the template would otherwise dead-end by design. Generate once,
# append to secrets.env (0600), and never print the value: it exists so the
# operator can hand it to clients, not so this script can echo it.
# A key already in the shell or secrets.env always wins; the function is a
# no-op then, and a no-op when the config does not reference the var at all
# (keyless LAN installs are untouched).
_seed_master_key() {
  [[ -f "$ROUTE_CONFIG" ]] || return 0
  grep -q "os.environ/LITELLM_MASTER_KEY" "$ROUTE_CONFIG" 2>/dev/null || return 0
  [[ -n "${LITELLM_MASTER_KEY:-}" ]] && return 0
  if [[ -f "$SECRETS" ]] && grep -qE '^[[:space:]]*(export[[:space:]]+)?LITELLM_MASTER_KEY=' "$SECRETS" 2>/dev/null; then
    return 0
  fi
  local key
  key="$(python3 -c "import secrets; print('sk-'+secrets.token_urlsafe(24))")"
  [[ -n "$key" ]] || die "could not generate LITELLM_MASTER_KEY (python3 unavailable?)."
  if [[ ! -f "$SECRETS" ]]; then
    mkdir -p "$(dirname "$SECRETS")"
    : > "$SECRETS"
  fi
  {
    echo ""
    echo "# Generated by host-reset.sh $(date -u +%Y-%m-%dT%H:%M:%SZ): front-door master_key."
    echo "export LITELLM_MASTER_KEY=$key"
  } >> "$SECRETS"
  # secrets.env holds every provider key; a seeded write must never leave it
  # looser than the documented 0600 (an earlier 0644 would otherwise survive).
  chmod 600 "$SECRETS"
  unset key
  ok "generated a LITELLM_MASTER_KEY for the front door -> $SECRETS (0600)."
  ok "the key itself is never printed; read it from $SECRETS to hand it to clients."
}

echo "================================================================="
echo "                    LLM-FERRY HOST RESET"
echo "================================================================="

# --- 0. Refuse to run on a client -------------------------------------------
# ferry decides host-vs-client purely on the presence of this file (see
# CLIENT_MODE in lib/ferry-core.zsh), so match it exactly rather than inventing a
# second, disagreeing definition. Running the host reset on a client would
# rebuild a checkout the client does not have and bounce a proxy it does not run.
if [[ -f "$HOME/.config/ferry/client.json" ]]; then
  echo "This machine has a ferry CLIENT profile (~/.config/ferry/client.json)."
  echo "host-reset.sh is for the host. To catch a client up, run:"
  echo "    curl -fsSL http://<host>:$SHARE_PORT/client-reset.sh | zsh"
  exit 1
fi
echo "Checkout:  $APP_DIR"
echo "Endpoint:  http://127.0.0.1:$PORT   Share: :$SHARE_PORT"
echo "Mode:      $( ((FULL)) && echo 'FULL — GPU lanes reload' || echo 'proxy + share only — GPU lanes untouched')"
echo "================================================================="

# --- 1. Fast-forward the checkout -------------------------------------------
# --ff-only, and a dirty-tree check ahead of it. A reset that rebased or merged
# would be rewriting the tree you develop in. Divergence and local edits are
# decisions for a human; being offline is not, so a failed fetch only warns.
if (( DO_PULL )); then
  say ">>> Fast-forwarding the checkout..."
  if ! git rev-parse --git-dir >/dev/null 2>&1; then
    warn "not a git checkout — skipping the pull."
  elif ! git diff --quiet || ! git diff --cached --quiet; then
    # Untracked files are fine and deliberately not counted: they cannot block a
    # fast-forward, and this repo normally carries a few.
    die "tracked files have uncommitted changes. Commit/stash them, or use --no-pull.
       $(git diff --name-only HEAD | sed 's/^/         /' | head -10)"
  elif ! git fetch --quiet 2>/dev/null; then
    warn "could not fetch (offline? no remote?) — rebuilding from the tree as it stands."
  else
    branch="$(git branch --show-current 2>/dev/null || echo '')"
    upstream="$(git rev-parse --abbrev-ref --symbolic-full-name '@{u}' 2>/dev/null || echo '')"
    if [[ -z "$upstream" ]]; then
      warn "branch '$branch' has no upstream — nothing to fast-forward."
    elif ! git merge-base --is-ancestor HEAD "$upstream" 2>/dev/null; then
      # HEAD is not an ancestor of upstream: either ahead (fine, nothing to pull)
      # or genuinely diverged (a human decision — never resolve it from a reset).
      if git merge-base --is-ancestor "$upstream" HEAD 2>/dev/null; then
        ok "ahead of $upstream — nothing to pull."
      else
        die "$branch has DIVERGED from $upstream. Resolve it by hand, or use --no-pull."
      fi
    else
      git pull --ff-only --quiet
      ok "at $(git rev-parse --short HEAD) ($upstream)"
    fi
  fi
else
  say ">>> Skipping the git pull (--no-pull)."
fi

# --- 2. Rebuild the CLI from lib/ -------------------------------------------
# `ferry` is a GENERATED artifact (build.zsh assembles it from lib/ferry-*.zsh).
# Editing a module without rebuilding leaves the host running the OLD code while
# the source says otherwise — and because ~/.local/bin/ferry is a symlink into
# this checkout, that stale build is what every host command runs.
echo ""
say ">>> Rebuilding ./ferry from lib/..."
[[ -f "$APP_DIR/build.zsh" ]] || die "no build.zsh in $APP_DIR."
# Invoked through the interpreter, not as ./build.zsh: a checkout that lost its
# exec bit (a fresh clone from an archive, a copied tree) exits 126 here, and the
# reset would abort on something that is not actually broken.
zsh "$APP_DIR/build.zsh" >/dev/null || die "build.zsh failed — the modules in lib/ do not assemble."
if zsh "$APP_DIR/build.zsh" --check >/dev/null 2>&1; then
  ok "ferry is in sync with lib/"
else
  die "ferry is still out of sync with lib/ after a rebuild — that should be impossible."
fi
chmod +x "$FERRY_BIN"

# --- 3. Re-link the global commands -----------------------------------------
# ln -sfn every time, on purpose. The failure this catches is not a MISSING link
# but a link that was replaced by a plain COPY at some point: the copy keeps
# working, keeps its old behaviour forever, and nothing ever reports it as stale.
# (Found exactly this on the host — a ferry-dash copy still probing lane names
# that were renamed three releases earlier.)
echo ""
say ">>> Re-linking ~/.local/bin..."
# A git worktree has its own $APP_DIR, so re-linking from one silently repoints
# every global ferry command at a branch checkout — and at a path that stops
# existing the moment the worktree is removed. Legitimate when you are testing a
# branch on the host, surprising otherwise, so warn rather than refuse.
if [[ "$(git rev-parse --git-dir 2>/dev/null)" != "$(git rev-parse --git-common-dir 2>/dev/null)" ]]; then
  warn "this is a git WORKTREE — ~/.local/bin will point at $APP_DIR"
  warn "re-run from the main checkout to point it back."
fi
mkdir -p "$HOME/.local/bin"
for tool in ferry ferry-dash; do
  src="$APP_DIR/$tool"
  dst="$HOME/.local/bin/$tool"
  [[ -f "$src" ]] || continue
  if [[ -L "$dst" && "$(readlink "$dst")" == "$src" ]]; then
    ok "$tool -> $src"
  else
    [[ -e "$dst" && ! -L "$dst" ]] && warn "$tool was a stale COPY, not a link — replacing it."
    ln -sfn "$src" "$dst"
    ok "$tool -> $src (relinked)"
  fi
done
case ":$PATH:" in
  *":$HOME/.local/bin:"*) ;;
  *) warn "~/.local/bin is not on your PATH — the linked commands will not resolve." ;;
esac

# --- 4. Validate the route config BEFORE anything live is touched -----------
# The host's answer to client-reset's validate-before-overwrite. litellm does not
# check its config beyond parsing it: a duplicate key, a dangling alias, or a
# missing env var all start cleanly and fail later, at request time, on one lane,
# in a way that looks like a provider outage. Everything here runs while the old
# proxy is still up and serving, so a bad edit costs a failed reset, not an
# endpoint.
echo ""
say ">>> Validating $ROUTE_CONFIG..."
[[ -f "$ROUTE_CONFIG" ]] || die "no route config at $ROUTE_CONFIG. Run 'ferry up' once to seed it from the template."

# v1.55.0 (#7): the Qwen3.8 (local-orch) and Nemotron (local-sub, :8093) MLX
# lanes were retired for ONE Inkling 2 Mini server on :8092 behind both names.
# A route config seeded before then still points the two local deployments at
# the retired ids and port, so local-sub would fail at request time. Rewrite
# ONLY those known retired values, line by line (comments survive), after a
# <name>.<UTC>.ferry.bak copy. A deployment pointed at anything else is the
# operator's own choice and is left alone. Idempotent: a second run changes nothing.
migrate_retired_local_lanes() {
  python3 - "$ROUTE_CONFIG" <<'MIGRATE_PY'
import os, re, shutil, sys, time
path = sys.argv[1]
INKLING = "lmstudio-community/Inkling-2-Mini-MLX-4bit"
RETIRED = ("mlx-community/Qwen3.8-27B-nvfp4",
           "mlx-community/NVIDIA-Nemotron-3-Nano-30B-A3B-NVFP4")
lines = open(path).read().split("\n")
out, lane, changed = [], None, 0
for line in lines:
    m = re.match(r"^\s*-\s*model_name:\s*['\"]?([\w.-]+)['\"]?\s*(#.*)?$", line)
    if m:
        lane = m.group(1) if m.group(1) in ("local-orch", "local-sub") else None
    elif lane:
        new = line
        for old in RETIRED:
            new = re.sub(r"(^\s*model:\s*['\"]?openai/)" + re.escape(old) + r"(?=['\"]?\s*(#.*)?$)",
                         r"\g<1>" + INKLING, new)
        new = re.sub(r"(^\s*api_base:\s*['\"]?http://127\.0\.0\.1:)8093(/v1['\"]?\s*(#.*)?$)",
                     r"\g<1>8092\2", new)
        if new != line:
            changed += 1
        line = new
    out.append(line)

# `schematron` ran on a local MLX backend (:8100) in v1.36.0 to v1.54.0; v1.55.0
# retired it, so a deployment still pointing there would 500 on every call.
# Only a block that still fronts loopback :8100 is touched; it is replaced
# whole by the cloud deployment the template ships (the backup keeps the old
# one). Anything else under that name is the operator's and is left alone.
def item_end(rows, start, dash):
    """Index just past the last content row of the list item at rows[start]."""
    end, k = start + 1, start + 1
    while k < len(rows):
        r = rows[k]
        body = r.strip()
        ind = len(r) - len(r.lstrip())
        if body and not body.startswith("#"):
            if ind <= dash:
                break
            end = k + 1
        k += 1
    return end

i = 0
while i < len(out):
    m = re.match(r"^(\s*)-\s*model_name:\s*['\"]?schematron['\"]?\s*(#.*)?$", out[i])
    if not m:
        i += 1
        continue
    dash = len(m.group(1))
    end = item_end(out, i, dash)
    block = "\n".join(out[i:end])
    if not re.search(r"api_base:\s*['\"]?http://(127\.0\.0\.1|localhost):8100/", block):
        i = end
        continue
    a, b = " " * (dash + 2), " " * (dash + 4)
    body = [
        f"{a}litellm_params:",
        f"{b}model: openrouter/inference-net/schematron-v2-turbo",
        f"{b}api_key: os.environ/OPENROUTER_API_KEY",
        f"{b}temperature: 0",
        f"{b}timeout: 600",
        f"{b}stream_timeout: 60",
        f"{b}extra_body:",
        f"{b}  provider:",
        f"{b}    sort: throughput",
        f"{a}model_info:",
        f"{b}public: true",
        f"{b}id: or-schematron-v2-turbo-primary",
    ]
    out[i + 1:end] = body
    changed += 1
    print("    schematron: moved off the retired local backend (:8100) to "
          "OpenRouter schematron-v2-turbo")
    i += 1 + len(body)

if not changed:
    print("    local lanes: nothing retired to migrate")
    sys.exit(0)
bak = f"{path}.{time.strftime('%Y%m%dT%H%M%SZ', time.gmtime())}.ferry.bak"
shutil.copy2(path, bak)
tmp = path + ".ferry-migrate.tmp"
with open(tmp, "w") as f:
    f.write("\n".join(out))
os.replace(tmp, path)
print(f"    local lanes: migrated {changed} line(s) to Inkling 2 Mini on :8092 "
      f"(previous config kept as {os.path.basename(bak)})")
MIGRATE_PY
}
migrate_retired_local_lanes || die "could not migrate the retired local lanes in $ROUTE_CONFIG; nothing was restarted."

# Seed before validating: the validator fails closed on a referenced-but-unset
# var, so a fresh master_key adoption would never get past this point without
# a key to find.
_seed_master_key

# Env vars are resolved the way ferry itself resolves them: the shell first, then
# secrets.env. Sourced in a subshell so the reset never carries keys further.
python3 - "$ROUTE_CONFIG" "$SECRETS" <<'PYEOF' || die "route config is not safe to serve — nothing was restarted."
import os, re, sys

cfg_path, secrets_path = sys.argv[1], sys.argv[2]
problems, notes = [], []

# --- env vars the config references ---
text = open(cfg_path).read()
referenced = sorted(set(re.findall(r"os\.environ/([A-Za-z_][A-Za-z0-9_]*)", text)))

env = dict(os.environ)
if os.path.exists(secrets_path):
    # A deliberately dumb KEY=VALUE reader: enough for the export lines ferry's
    # own secrets.env carries, and it never executes the file.
    for line in open(secrets_path):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line[7:].strip() if line.startswith("export ") else line
        if "=" in line:
            k, v = line.split("=", 1)
            env.setdefault(k.strip(), v.strip().strip("'\""))
else:
    notes.append(f"no {secrets_path} — env vars must come from the shell")

missing = [k for k in referenced if not env.get(k)]
if missing:
    problems.append("env vars referenced by the config but unset (those lanes will 401): "
                    + ", ".join(missing))

# --- parse, with duplicate keys treated as the error they are ---
try:
    import yaml
except ImportError:
    notes.append("pyyaml not installed — skipped the parse, alias, and fallback checks")
    yaml = None

if yaml is not None:
    class StrictLoader(yaml.SafeLoader):
        pass

    def no_duplicates(loader, node, deep=False):
        # PyYAML (and litellm) silently keep the LAST of a duplicated key. That is
        # how a `flash` deployment ended up carrying the model_info id of its own
        # fallback: two model_info blocks, one config, no error anywhere.
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in mapping:
                raise yaml.constructor.ConstructorError(
                    None, None, f"duplicate key {key!r} at line {key_node.start_mark.line + 1}",
                    key_node.start_mark)
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    StrictLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, no_duplicates)

    try:
        cfg = yaml.load(open(cfg_path), Loader=StrictLoader) or {}
    except yaml.YAMLError as e:
        print(f"    YAML error: {e}", file=sys.stderr)
        sys.exit(1)

    deployments = cfg.get("model_list") or []
    if not deployments:
        problems.append("model_list is empty or missing — the proxy would serve no lanes")

    names = set()
    for i, d in enumerate(deployments):
        if not isinstance(d, dict):
            problems.append(f"model_list[{i}] is not a mapping")
            continue
        n = d.get("model_name")
        if not n:
            problems.append(f"model_list[{i}] has no model_name")
            continue
        names.add(n)
        if not (d.get("litellm_params") or {}).get("model"):
            problems.append(f"deployment '{n}' has no litellm_params.model")

    # An alias pointing at a name that does not exist resolves to nothing: the
    # request 400s at call time, and because a hidden alias never appears in
    # /v1/models there is no listing that would have shown the typo.
    #
    # litellm reads model_group_alias from router_settings. Looking only at the
    # top level finds nothing and reports a clean "0 aliases" on a config that is
    # full of them — which then makes the verify step below call every hidden
    # lane missing. Checked in both places for that reason.
    router = cfg.get("router_settings") or {}
    aliases = router.get("model_group_alias") or cfg.get("model_group_alias") or {}
    for alias, target in aliases.items():
        t = target.get("model") if isinstance(target, dict) else target
        if t not in names:
            problems.append(f"model_group_alias '{alias}' -> '{t}', which is not in model_list")

    # A fallback chain naming a lane that does not exist fails silently on the
    # hop that matters — under load, exactly when the fallback was the point.
    for entry in router.get("fallbacks") or []:
        for src, targets in entry.items():
            if src not in names and src not in aliases:
                problems.append(f"fallback source '{src}' is not a lane")
            for t in targets or []:
                if t not in names and t not in aliases:
                    problems.append(f"fallback '{src}' -> '{t}', which is not a lane")

    print(f"    {len(deployments)} deployments, {len(aliases)} aliases, "
          f"{len(referenced)} env refs")

for n in notes:
    print(f"    note: {n}")
for p in problems:
    print(f"    PROBLEM: {p}", file=sys.stderr)
sys.exit(1 if problems else 0)
PYEOF
ok "route config is valid"

# --- 5. Restart -------------------------------------------------------------
echo ""
if (( FULL )); then
  # Decide BEFORE `ferry down`: afterwards nothing is listening and "were they
  # running" is unanswerable. The local lanes return only on an opt-in.
  RELAUNCH_LOCAL=0
  if local_opted_in; then
    RELAUNCH_LOCAL=1
  elif local_lanes_running; then
    RELAUNCH_LOCAL=1
  fi
  if (( RELAUNCH_LOCAL )); then
    say ">>> FULL restart: stopping everything, then reloading the GPU lanes (opted in / were running)..."
    "$FERRY_BIN" down
    "$FERRY_BIN" up --with-local --port "$PORT"
  else
    say ">>> FULL restart: stopping everything, then relaunching the cloud lanes (local GPU lanes are opt-in and were not running)..."
    "$FERRY_BIN" down
    "$FERRY_BIN" up --route --port "$PORT"
  fi
else
  # `ferry up --route` reads the SAME litellm.yaml the stack does, so bouncing it
  # re-reads the config without touching the MLX servers — litellm reaches those
  # over HTTP on 127.0.0.1, and a running lane does not care that its front door
  # restarted. This is the whole reason the default is cheap.
  say ">>> Bouncing the proxy (GPU lanes left running)..."
  "$FERRY_BIN" up --route --port "$PORT"
  # A pre-v1.55.0 local server left running keeps serving a retired model (or
  # holds a retired port) until the GPU lanes reload; this path never reloads
  # them, so say so instead of letting the route 404 on the new model id.
  _stale_local=""
  for _p in 8093 8100; do
    lsof -nP -iTCP:"$_p" -sTCP:LISTEN >/dev/null 2>&1 && _stale_local="$_stale_local :$_p"
  done
  _orch_pid="$(lsof -t -iTCP:"$LOCAL_ORCH_PORT" -sTCP:LISTEN 2>/dev/null | head -1)"
  if [[ -n "$_orch_pid" ]] && ! ps -p "$_orch_pid" -o args= 2>/dev/null | grep -q "Inkling-2-Mini"; then
    _stale_local="$_stale_local :$LOCAL_ORCH_PORT"
  fi
  if [[ -n "$_stale_local" ]]; then
    warn "retired local model server(s) still running on$_stale_local: run 'ferry update --host --full' to reload onto Inkling 2 Mini."
  fi
fi

# Share server: it must be STOPPED before it is started. `ferry share` scans
# UPWARD for a free port, so starting a second one while the first still holds
# :$SHARE_PORT lands it on :$((SHARE_PORT+1)) — where it happily serves, injects
# its own port into the client scripts, and leaves every published URL pointing
# at the old server. `ferry down` already reaps it in the --full path.
echo ""
say ">>> Restarting the share server on :$SHARE_PORT..."
pkill -f "ferry-share-marker" 2>/dev/null || true
waited=0
while lsof -nP -iTCP:"$SHARE_PORT" -sTCP:LISTEN >/dev/null 2>&1; do
  (( waited >= 10 )) && die "port $SHARE_PORT is still held after ${waited}s — 'ferry share' would roll to $((SHARE_PORT+1)) and every published client URL would break."
  sleep 1
  waited=$(( waited + 1 ))
done
"$FERRY_BIN" share >/dev/null
waited=0
while ! lsof -nP -iTCP:"$SHARE_PORT" -sTCP:LISTEN >/dev/null 2>&1; do
  (( waited >= 10 )) && die "share server did not bind :$SHARE_PORT. Check ${TMPDIR:-/tmp}/ferry-logs/share-$SHARE_PORT.log"
  sleep 1
  waited=$(( waited + 1 ))
done
ok "share server is on :$SHARE_PORT"

# Reverse relay: a plain background process like the share server, so a reboot
# drops it too. Unlike the share server it is NEVER restarted here: every
# published client is a live connection into it, and a bounce drops them all.
# Start it only when the port is free; leave ferry's own relay alone.
echo ""
relay_holder=$(lsof -t -nP -iTCP:"$RELAY_PORT" -sTCP:LISTEN 2>/dev/null | head -1) || true
if [[ ! -f "$HOME/.config/ferry/relay-token" ]]; then
  say "    relay not set up on this host (run 'ferry relay' once to enable it); skipping"
elif [[ -z "$relay_holder" ]]; then
  say ">>> Starting the reverse relay on :$RELAY_PORT..."
  # Output discarded: the relay banner prints its token.
  "$FERRY_BIN" relay >/dev/null 2>&1 || true
  waited=0
  while ! lsof -nP -iTCP:"$RELAY_PORT" -sTCP:LISTEN >/dev/null 2>&1; do
    (( waited >= 10 )) && break
    sleep 1
    waited=$(( waited + 1 ))
  done
  if lsof -nP -iTCP:"$RELAY_PORT" -sTCP:LISTEN >/dev/null 2>&1; then
    ok "relay is on :$RELAY_PORT"
  else
    warn "relay did not bind :$RELAY_PORT (optional; continuing). Check ${TMPDIR:-/tmp}/ferry-logs/relay-$RELAY_PORT.log"
  fi
elif ps -p "$relay_holder" -o args= 2>/dev/null | grep -q "ferry-relay-marker"; then
  ok "relay already on :$RELAY_PORT (left running: restarting it would drop every published client)"
else
  say "    WARNING: :$RELAY_PORT is held by PID $relay_holder, which is not ferry's relay; not starting one."
fi

# --- 5b. Wait for the endpoint before anything reads from it ----------------
# `ferry up --route` returns the moment it forks — unlike stack mode it never
# polls for readiness. Re-applying the takeover against a proxy that is not
# listening yet costs the takeover's OWN validation: cmd_opencode queries
# /v1/models to check the lane pair it is about to write, and on a connection
# refusal it degrades to "wiring the lane pair unchecked" and writes anyway.
# A wrong lane name would then land in all three configs unremarked. Observed on
# the first live run of this script, which is why the wait sits here and not
# after the re-apply.
echo ""
say ">>> Waiting for the endpoint on :$PORT..."
# /health/liveliness, not /v1/models: this loop only asks "is the process
# serving HTTP", and under general_settings.master_key (v1.22.0) the catalogue
# route answers 401 to an unauthenticated probe. liveliness is one of litellm's
# public routes, so the probe needs no key and behaves identically with or
# without one. The catalogue itself is checked with auth in the verifier below.
waited=0
while ! curl -fsS -m 3 "http://127.0.0.1:$PORT/health/liveliness" >/dev/null 2>&1; do
  (( waited >= 60 )) && die "the endpoint never came up on :$PORT. Check ${TMPDIR:-/tmp}/ferry-logs/cloud-proxy-$PORT.log"
  sleep 2
  waited=$(( waited + 2 ))
done
ok "endpoint answering (${waited}s)"

# --- 6. Re-apply the opencode takeover to the HOST's own configs ------------
# Wiring the host to its own endpoint is the point of running one: every tool on
# this box then shares the lanes, the fallback chain, and the observability, and
# none of them needs its own key.
#
# THE DEFAULT TARGET IS $OPENCODE_CONFIG WHEN SET, NOT THE HARDCODED PATH.
# This is the one place host-reset must NOT copy client-reset. A client is a
# fresh machine whose opencode reads the stock location, so client-reset strips
# OPENCODE_CONFIG to stop a stray export redirecting all three writes onto one
# file. A HOST is a machine someone develops on, and here that variable is
# frequently the whole mechanism: exported globally from a dotfiles repo to a
# config that lives outside ~/.config/opencode entirely.
#
# Stripping it there does not neutralise a stray value, it discards the only
# pointer to the live config - so the takeover lands on a file opencode never
# reads, prints "Config written", and changes nothing. Shipped that way in
# v1.8.7 and found on this very host, where OPENCODE_CONFIG points into a
# dotfiles adapter directory. cmd_opencode's own comment warns about exactly
# this; the warning just did not survive the copy from client-reset.
#
# The two ferry PROFILES still go through `env -u`: they are addressed by
# absolute path on purpose, and an inherited OPENCODE_CONFIG could only redirect
# them onto each other.
#
# --host/--port stay explicit for client-reset's reason: never let the config's
# baseURL be decided by an inference about which machine this is.
# The local-lane guardrails, which clients get from client-bootstrap.sh and the
# host previously got from nowhere. Installed here as well as in `ferry install`
# because this is the catch-up path: a host provisioned before they existed will
# never re-run the installer.
echo ""
say ">>> Installing the opencode local-lane guardrails..."
# Copied straight from the checkout rather than routed through the CLI: this
# script always runs from a checkout, so there is no version coupling and no
# flag that an older `ferry` on PATH might not have.
#
# Both are GLOBAL opencode paths (`~/.config/opencode/command(s)/…`,
# `~/.config/opencode/skill(s)/…`), independent of $OPENCODE_CONFIG — so they
# land correctly even on a host whose config lives outside ~/.config/opencode.
if [[ -f "$APP_DIR/opencode/command/fan-out.md" ]]; then
  mkdir -p "$HOME/.config/opencode/command" "$HOME/.config/opencode/skill/spawning-subagents"
  cp "$APP_DIR/opencode/command/fan-out.md" "$HOME/.config/opencode/command/fan-out.md"
  cp "$APP_DIR/opencode/skills/spawning-subagents/SKILL.md" \
     "$HOME/.config/opencode/skill/spawning-subagents/SKILL.md"
  ok "/fan-out + spawning-subagents installed"
else
  warn "no opencode/ in the checkout - guardrails not installed."
fi

# The goal-plugin usage skill, on the same catch-up footing. `ferry opencode`
# below installs it too, but only when ferry's OWN goal entry is the one in the
# config - a host carrying a local fork of the plugin gets the wiring and would
# otherwise never get the doctrine. Copying it here is unconditional, so a host
# provisioned before the skill existed picks it up on the next reset either way.
if [[ -f "$APP_DIR/opencode/skills/using-the-goal-plugin/SKILL.md" ]]; then
  mkdir -p "$HOME/.config/opencode/skill/using-the-goal-plugin"
  cp "$APP_DIR/opencode/skills/using-the-goal-plugin/SKILL.md" \
     "$HOME/.config/opencode/skill/using-the-goal-plugin/SKILL.md"
  ok "using-the-goal-plugin skill installed"
else
  warn "no opencode/skills/using-the-goal-plugin in the checkout - skill not installed."
fi

echo ""
say ">>> Re-applying the opencode takeover (host -> its own endpoint)..."
RESET_FAILED=0

oc_default="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.json}"
if [[ -n "${OPENCODE_CONFIG:-}" ]]; then
  echo "    (default target from \$OPENCODE_CONFIG - this host does not use the stock path)"
fi
echo "    -> $oc_default"
# FERRY_GOAL_SKILL_QUIET: the skill was reported once above, and each `ferry
# opencode` below is a fresh process whose own one-report-line guard cannot see
# the other three. Without this, one reset announces the same single install
# five times. The copy still happens in every one of them.
FERRY_GOAL_SKILL_QUIET=1 "$FERRY_BIN" opencode --host 127.0.0.1 --port "$PORT" --config "$oc_default" || RESET_FAILED=1

for oc_target in \
  "$HOME/.config/ferry/opencode-cloud.json|" \
  "$HOME/.config/ferry/opencode-local.json|--local" \
  "$HOME/.config/ferry/opencode-super.json|--super"
do
  oc_path="${oc_target%%|*}"
  oc_flag="${oc_target#*|}"
  [[ "$oc_path" == "$oc_default" ]] && continue   # already written above
  echo "    -> $oc_path"
  if ! FERRY_GOAL_SKILL_QUIET=1 env -u OPENCODE_CONFIG "$FERRY_BIN" opencode \
        --host 127.0.0.1 --port "$PORT" --config "$oc_path" $oc_flag; then
    RESET_FAILED=1
  fi
done

# The shell wrappers that SELECT between the two files just written. These were
# installed only by client-bootstrap.sh, so a host had the configs and no way to
# pick one; see _ferry_install_host_wrappers for the marker-collision detail.
if ! "$FERRY_BIN" opencode --wrappers; then
  RESET_FAILED=1
fi

# The claude-ferry profiles' zshrc block gets the same refresh.
if ! "$FERRY_BIN" claude --wrappers --host 127.0.0.1 --port "$PORT"; then
  RESET_FAILED=1
fi

# Cline (VS Code) gets its provider config pointed at this host too — no
# --wrappers step: `ferry cline` writes ~/.cline files, not zshrc blocks.
if ! "$FERRY_BIN" cline --host 127.0.0.1 --port "$PORT"; then
  RESET_FAILED=1
fi

# Codex CLI: like claude, the wrappers live in ~/.zshrc, so `--wrappers`
# re-bakes just that block pointed at this host (no codex.json record on the
# host path, same as `ferry claude --wrappers`). ~/.codex is never touched.
if ! "$FERRY_BIN" codex --wrappers --host 127.0.0.1 --port "$PORT"; then
  RESET_FAILED=1
fi

# Prime Agent: its provider lives in models.json (default ~/.prime/agent), so
# like cline there is no --wrappers step; the surgical edit is idempotent.
if ! "$FERRY_BIN" prime --host 127.0.0.1 --port "$PORT"; then
  RESET_FAILED=1
fi

# --- 7. Verify against the running endpoint ---------------------------------
# Nothing above proves the lanes answer. Ask the endpoint, then check the local
# backend separately: litellm lists local-orch and local-sub whether or not an
# MLX server is behind them (both front the one server on :LOCAL_ORCH_PORT), so "listed" is not "reachable" and reporting the
# listing as health is how a dead GPU lane stays invisible until a client hits it.
echo ""
say ">>> Verifying..."
LOCAL_WANTED=0
if local_opted_in || (( ${RELAUNCH_LOCAL:-0} )); then
  LOCAL_WANTED=1
elif (( ! FULL )) && local_lanes_running; then
  LOCAL_WANTED=1
fi
python3 - "$PORT" "$ROUTE_CONFIG" "$LOCAL_ORCH_PORT" "$SECRETS" "$LOCAL_WANTED" <<'PYEOF' || RESET_FAILED=1
import json, os, re, socket, sys, urllib.error, urllib.request

port, cfg_path, orch_port, secrets_path = (
    sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4])
# 5th argv: "1" when the operator opted in to the local GPU lanes (or they were
# running), so a DOWN backend is a fault. "0" = local lanes are off by design.
local_wanted = len(sys.argv) > 5 and sys.argv[5] == "1"

# v1.22.0: general_settings.master_key gates /v1/models behind a bearer.
# Resolve the key the way ferry does — shell first, then secrets.env (the same
# dumb KEY=VALUE read the validator uses, never sourcing the file) — and present
# it when we have one. A 401 with no key at hand degrades the listing to a note
# instead of crashing the run; a key that is REJECTED is a real problem, because
# it means the running proxy was started under a different key than this reset
# would serve.
def load_master_key():
    k = os.environ.get("LITELLM_MASTER_KEY")
    if k:
        return k
    if os.path.exists(secrets_path):
        for line in open(secrets_path):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if line.startswith("LITELLM_MASTER_KEY="):
                return line.split("=", 1)[1].strip().strip("'\"")
    return None

key_rejected = False
served, listing_known = [], True
req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/models")
master_key = load_master_key()
if master_key:
    req.add_header("Authorization", f"Bearer {master_key}")
try:
    with urllib.request.urlopen(req, timeout=5) as r:
        served = [m["id"] for m in json.load(r).get("data", [])]
except urllib.error.HTTPError as e:
    if e.code != 401:
        raise
    listing_known = False
    if master_key:
        key_rejected = True
        print("    PROBLEM: /v1/models rejected LITELLM_MASTER_KEY — the running proxy "
              "was started under a different key than the shell/secrets.env one.",
              file=sys.stderr)
    else:
        print("    note: the front door required auth on /v1/models (the proxy runs "
              "behind master_key) but LITELLM_MASTER_KEY is in neither the shell nor "
              f"{secrets_path} — the lane listing below is skipped. Add the key to "
              "secrets.env to restore this check.")
if listing_known:
    print("    Lanes served: " + " ".join(served))

# A hidden alias resolves on request but is deliberately absent from /v1/models,
# so the listing alone cannot confirm it. Read the declared aliases out of the
# config and count those as resolvable too — otherwise the housekeeper lane looks
# broken on every single run.
aliases, aliases_known = set(), True
try:
    import yaml
    cfg = yaml.safe_load(open(cfg_path)) or {}
    # Under router_settings, where litellm reads it — see the validator above.
    aliases = set(((cfg.get("router_settings") or {}).get("model_group_alias")
                   or cfg.get("model_group_alias") or {}).keys())
except Exception as e:
    # Without the alias list a hidden lane is indistinguishable from a missing
    # one. Downgrade to a warning rather than failing the reset on every hidden
    # alias — a false red here would train you to ignore this whole section.
    aliases_known = False
    print(f"    note: could not read aliases from the config ({e}) — "
          f"hidden lanes are reported below but not enforced.")
resolvable = set(served) | aliases
if aliases:
    print("    Hidden aliases: " + " ".join(sorted(aliases)) + "  (resolve on request, absent from /v1/models by design)")

# Every lane the host's own opencode configs name must be reachable. This is the
# check that would have caught a lane rename landing in ferry but not in the
# config, or the reverse.
# The DEFAULT config is wherever this host actually reads it from, which is
# $OPENCODE_CONFIG when that is exported. Verifying the stock path instead would
# check a file the writer may not even have touched - a verifier confirming its
# own output rather than the live end state, which is how v1.8.7 reported three
# green ticks over an untouched config.
CONFIGS = [os.environ.get("OPENCODE_CONFIG") or "~/.config/opencode/opencode.json",
           "~/.config/ferry/opencode-cloud.json",
           "~/.config/ferry/opencode-local.json"]
failed = key_rejected
for c in CONFIGS:
    p = os.path.expanduser(c)
    if not os.path.exists(p):
        print(f"    {c}: MISSING", file=sys.stderr); failed = True; continue
    raw = open(p).read()
    raw = re.sub(r"/\*.*?\*/", "", raw, flags=re.S)
    raw = re.sub(r"(?m)^\s*//.*$", "", raw)
    raw = re.sub(r",(\s*[}\]])", r"\1", raw)
    try:
        cfg = json.loads(raw)
    except Exception as e:
        print(f"    {c}: does not parse ({e})", file=sys.stderr); failed = True; continue
    wanted = set()
    for v in (cfg.get("agent") or {}).values():
        m = (v or {}).get("model", "")
        if m.startswith("ferry/"):
            wanted.add(m.split("/", 1)[1])
    for key in ("model", "small_model"):
        m = cfg.get(key, "")
        if isinstance(m, str) and m.startswith("ferry/"):
            wanted.add(m.split("/", 1)[1])
    bad = sorted(w for w in wanted if w not in resolvable)
    if bad and aliases_known and listing_known:
        print(f"    {os.path.basename(p)}: names {', '.join(bad)} — NOT served", file=sys.stderr)
        failed = True
    elif bad:
        why = "auth blocked the listing" if not listing_known else "see the note above"
        print(f"    {os.path.basename(p)}: {', '.join(bad)} unconfirmed ({why})")
    else:
        print(f"    {os.path.basename(p)}: {' '.join(sorted(wanted))} ✓")

# The local backend, probed directly. litellm lists these lanes regardless.
for label, p in (("local-orch + local-sub", orch_port),):
    s = socket.socket(); s.settimeout(1)
    up = s.connect_ex(("127.0.0.1", p)) == 0
    s.close()
    if up:
        print(f"    {label} backend :{p} ✓")
    elif not local_wanted:
        print(f"    {label} backend :{p} off (local GPU lanes are opt-in: "
              f"FERRY_LOCAL=1 or 'ferry up --with-local')")
    else:
        print(f"    {label} backend :{p} DOWN — calls to that lane will fail. "
              f"Reload it with: ./host-reset.sh --full")

sys.exit(1 if failed else 0)
PYEOF

# Once everything above is up (also after a soft verify failure): (re)install the login autostart, so the
# RunAtLoad boot it fires finds the endpoint, share server and relay running.
# Skip with FERRY_AUTOSTART=0; macOS only (launchd).
if [[ "$(uname -s)" == "Darwin" && "${FERRY_AUTOSTART:-1}" != "0" ]]; then
  "$FERRY_BIN" autostart install --quiet || say "warning: could not install the login autostart (ferry autostart install)"
fi

echo ""
echo "================================================================="
if [[ $RESET_FAILED -eq 1 ]]; then
  echo "\033[1;31mDONE WITH ERRORS\033[0m — see the lines above."
  exit 1
fi
echo "\033[1;32mHOST RESET COMPLETE\033[0m"
echo "Previous opencode configs are kept beside each file as <name>.<UTC>.jsonc."
echo "Previous cline configs are kept beside each file as <name>.<UTC>.ferry.bak."
echo "Previous Prime Agent models.json versions are kept beside it as models.json.<UTC>.ferry.bak."
if (( ! FULL )); then
  echo "The GPU lanes were left as they were (local lanes are opt-in). Use --full to bounce them."
fi
echo "Catch clients up:  curl -fsSL http://<host>:$SHARE_PORT/client-reset.sh | zsh"
echo "================================================================="

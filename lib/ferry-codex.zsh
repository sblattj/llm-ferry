# ferry codex — point the OpenAI Codex CLI at the ferry endpoint by lane name.
#
# Codex speaks the Responses API (POST <base_url>/responses) and nothing else —
# `wire_api = "chat"` is removed in 0.158 and config load fails on it — and the
# ferry front door serves /v1/responses. Everything Codex needs rides on `-c`
# overrides at the command line:
#
#   * NOT CODEX_HOME: a separate CODEX_HOME loses the user's ChatGPT login,
#     history and sessions.
#   * NOT legacy [profiles]: 0.158 rejects them; the new-style profile is a
#     file inside ~/.codex, which this command must never touch.
#   * The key travels in the FERRY_CODEX_KEY env var (config's `env_key`),
#     never argv, so it stays out of `ps`.
#
# The user's ~/.codex/config.toml and CODEX_HOME are NEVER read or written
# here. An unknown lane name makes Codex print a non-fatal "Model metadata for
# `X` not found. Defaulting to fallback metadata" warning; the request is
# still sent, so it is acceptable for lane names.
#
# Host and port are BAKED into the wrappers at install time on purpose: the
# function must work with ferry down, so there is no runtime lookup to fail.
# Re-running `ferry codex --host ...` rewrites them; that is the whole point of
# replacing the marked block below. The client name and the key are NOT baked:
# see lib/ferry-wrapperid.zsh.

FERRY_CX_MARK_START="# >>> ferry codex profiles >>>"
FERRY_CX_MARK_END="# <<< ferry codex profiles <<<"

# Codex validates a spawn_agent `model` argument CLIENT-SIDE against its model
# catalog, even under a custom provider, so the tier names (heavy, medium,
# light, super-light) must exist in a catalog or the call dies with "Unknown
# model" before reaching ferry. `model_catalog_json` (a top-level Codex config
# key) points Codex at a catalog file; this writes it. Entries are deep copies
# of the newest listed gpt-<ver>-<family> models in the user's own
# models_cache.json (astra -> heavy, sol -> medium, luna -> light and
# super-light) so Codex keeps real context/reasoning metadata; a missing cache
# or family falls back to a minimal embedded entry (the field set Codex 0.159.3
# requires: slug, display_name, supported_reasoning_levels, shell_type,
# visibility, supported_in_api, priority, support_verbosity, truncation_policy,
# experimental_supported_tools, and base_instructions or model_messages). The
# cache is only READ; no secrets land in the catalog.
_ferry_write_codex_catalog() {
  python3 - "$HOME/.config/ferry/codex-catalog.json" \
      "${CODEX_HOME:-$HOME/.codex}/models_cache.json" <<'PYEOF'
import copy, json, os, re, sys

out, cache = sys.argv[1:3]
TIERS = [("heavy", "astra"), ("medium", "sol"), ("light", "luna"),
         ("super-light", "luna")]
DESC = {"heavy": "Ferry heavy lane", "medium": "Ferry medium lane",
        "light": "Ferry light lane (flash)",
        "super-light": "Ferry super-light lane (super-flash)"}
MINIMAL = {
    "supported_reasoning_levels": [
        {"effort": e, "description": e} for e in ("low", "medium", "high")],
    "shell_type": "shell_command",
    "visibility": "list",
    "supported_in_api": True,
    "support_verbosity": False,
    "truncation_policy": {"mode": "tokens", "limit": 10000},
    "experimental_supported_tools": [],
    "base_instructions": "You are a coding agent.",
}

IDENTITY = re.compile(r"an agent based on GPT-\d+(?:\.\d+)*")

def rename(node, lane):
    if isinstance(node, str):
        return IDENTITY.sub(lane, node)
    if isinstance(node, list):
        return [rename(v, lane) for v in node]
    if isinstance(node, dict):
        return {k: rename(v, lane) for k, v in node.items()}
    return node

best = {}  # family -> (version tuple, entry)
try:
    with open(cache) as f:
        models = json.load(f).get("models") or []
    for m in models:
        if not isinstance(m, dict) or m.get("visibility") != "list":
            continue
        mt = re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-(astra|sol|luna)",
                          str(m.get("slug", "")))
        if not mt:
            continue
        ver = tuple(int(x) for x in mt.group(1).split("."))
        fam = mt.group(2)
        if fam not in best or ver > best[fam][0]:
            best[fam] = (ver, m)
except Exception:
    best = {}

entries = []
for i, (slug, fam) in enumerate(TIERS, 1):
    e = copy.deepcopy(best[fam][1]) if fam in best else copy.deepcopy(MINIMAL)
    # High effort everywhere: the copied entries carry OpenAI's defaults (low
    # for gpt-6.1-sol), which spawned subagents would otherwise inherit.
    e.update({"slug": slug, "display_name": slug, "description": DESC[slug],
              "priority": i, "visibility": "list",
              "default_reasoning_level": "high",
              "multi_agent_reasoning_effort": "high"})
    # OpenAI's entries also switch Codex to code-mode tools (tool_mode
    # "code_mode_only", the responses-lite wire, freeform apply_patch). A ferry
    # backend such as GLM then narrates or writes functions.exec(...) as text
    # instead of calling the tool, so the tiers keep plain function tools.
    for key in ("tool_mode", "use_responses_lite", "apply_patch_tool_type"):
        e.pop(key, None)
    # The copied prompts say "You are Codex, an agent based on GPT-6", so a
    # ferry backend asked its model reports GPT-6. Name the lane instead; the
    # upstream model behind it is the front door's choice, unknown here.
    e = rename(e, 'an agent running on the llm-ferry "%s" lane' % slug)
    entries.append(e)

os.makedirs(os.path.dirname(out), exist_ok=True)
tmp = out + ".tmp"
with open(tmp, "w") as f:
    json.dump({"models": entries}, f, indent=2)
    f.write("\n")
os.chmod(tmp, 0o644)
os.replace(tmp, out)
PYEOF
}

_ferry_install_codex_wrappers() {
  local cx_host="$1" cx_port="$2" cx_key="${3:-}"
  local rc="$HOME/.zshrc"
  local -a retire=()
  # Same as the claude wrappers: the key is saved privately, never in the block,
  # and a device key retires the master an older block had in it.
  if [[ "${(L)cx_key}" == fk-* ]]; then retire=(--retire-master); fi
  _ferry_wrapper_save_key codex "$cx_key" || return 1

  # The wrappers reference this file; write it first so a wrapper never points
  # at nothing. A failure only costs subagent model names, so warn, don't abort.
  _ferry_write_codex_catalog || echo "    WARNING: could not write ~/.config/ferry/codex-catalog.json" >&2

  # QUOTED heredoc so $HOME / $@ / $FERRY_FLEET survive verbatim; host, port
  # and the lookup ride as placeholder tokens filled in right after.
  local block
  block=$(cat <<'EOF'
# >>> ferry codex profiles >>>
# Installed by `ferry codex` / host-reset.sh. Codex is pointed at ferry with
# `-c` overrides, never CODEX_HOME or [profiles]: the user's ~/.codex
# (config.toml, ChatGPT login, history) is left completely alone. The base URL
# carries /v1 because Codex appends /responses itself. The key travels in the
# FERRY_CODEX_KEY env var, never argv. User args come LAST, so `-m other-lane`
# or their own `-c` overrides the lane picked here.
#
# model_catalog_json + developer_instructions: Codex validates spawn_agent's
# `model` client-side against its model catalog, so a catalog of the tier names
# (~/.config/ferry/codex-catalog.json, written by `ferry codex`) makes
# heavy / medium / light / super-light legal subagent models; the instruction
# override tells Codex to pass those names, never an OpenAI id (ferry 400s on
# them). model_reasoning_effort=high plus the catalog's high defaults run the
# parent and spawned subagents at high effort. light / super-light resolve to flash / super-flash at the front door.
#
# Host, port: baked at install time, because the wrapper must work with ferry
# down. The client name and the key are looked up in ~/.config/ferry at each
# launch: the key is the one given to `ferry codex --key`, else client.json's
# api_key, else its master_key, else 'local'. There is deliberately no bare `codex` function. `codex` is
# resolved by name at run time so a user's own function/alias still applies.
unalias codex-ferry codex-ferry-flash 2>/dev/null

__FERRY_CX_LOOKUP__

_codex_ferry_run() {
  local model="$1" ferry_name ferry_key; shift
  _codex_ferry_id || return 1
  local hdrs="{\"X-Ferry-Client\"=\"${ferry_name}\""
  [[ -n "${FERRY_FLEET:-}" ]] && hdrs+=",\"X-Ferry-Fleet\"=\"${FERRY_FLEET}\""
  hdrs+='}'
  FERRY_CODEX_KEY="$ferry_key" codex \
      -c model_provider=ferry \
      -c 'model_providers.ferry.name="Ferry"' \
      -c 'model_providers.ferry.base_url="http://__FERRY_CX_HOST__:__FERRY_CX_PORT__/v1"' \
      -c 'model_providers.ferry.env_key="FERRY_CODEX_KEY"' \
      -c 'model_providers.ferry.wire_api="responses"' \
      -c 'model_reasoning_effort="high"' \
      -c 'model_catalog_json="'"$HOME"'/.config/ferry/codex-catalog.json"' \
      -c 'developer_instructions="FERRY ROUTING: this session runs on the llm-ferry endpoint. Its subagent models are the tier names heavy, medium, light and super-light; pass the tier name itself as the spawn_agent model, never an OpenAI model id."' \
      -c "model_providers.ferry.http_headers=${hdrs}" \
      -c "model=\"${model}\"" \
      "$@"
}

# codex-ferry: the cloud driver lane.
codex-ferry() { _codex_ferry_run heavy "$@"; }
# codex-ferry-flash: the cloud worker lane.
codex-ferry-flash() { _codex_ferry_run flash "$@"; }
# <<< ferry codex profiles <<<
EOF
)
  block="${block//__FERRY_CX_HOST__/$cx_host}"
  block="${block//__FERRY_CX_PORT__/$cx_port}"
  block="${block//__FERRY_CX_LOOKUP__/$(_ferry_wrapper_lookup _codex_ferry_id codex)}"
  if ! print -r -- "$block" | _ferry_rc_edit "$rc" "${retire[@]}" \
        --pair "$FERRY_CX_MARK_START" "$FERRY_CX_MARK_END"; then
    echo "    The codex wrappers were not installed." >&2
    return 1
  fi

  echo ">>> codex shell wrappers installed in $rc:"
  echo "    codex-ferry        -> cloud driver lane: heavy"
  echo "    codex-ferry-flash  -> cloud worker lane: flash"
  echo "    model catalog: ~/.config/ferry/codex-catalog.json (heavy, medium, light, super-light)"
  echo "    (bare 'codex' and ~/.codex are untouched — run: source $rc)"
}

_ferry_codex_usage() {
  cat <<'EOF'
ferry codex — point the OpenAI Codex CLI at the ferry endpoint by lane name.

Usage:
  ferry codex [--host H] [--port P] [--key K] [--wrappers]

  (no flags)   Install the ~/.zshrc wrappers (codex-ferry / codex-ferry-flash)
               write ~/.config/ferry/codex.json
               (the lane map) and ~/.config/ferry/codex-catalog.json (the tier
               names as a Codex model catalog, so spawn_agent accepts them). Host resolves from --host, else
               ~/.config/ferry/client.json; on a host machine (no client.json)
               it defaults to 127.0.0.1:8090.
  --wrappers   Install ONLY the zshrc wrappers (used by host-reset.sh).
  --host H     Endpoint host to bake into the wrappers.
  --port P     Endpoint port (default 8090).
  --key K      Bearer token the wrappers send (via the FERRY_CODEX_KEY env
               var, never argv). Kept in ~/.config/ferry/codex.key (mode 0600),
               never in ~/.zshrc; a run without --key removes it. Default,
               looked up at each launch: client.json's api_key, falling back to
               master_key; else 'local'.

Codex is wired with `-c` overrides at launch (Responses API, /v1/responses);
~/.codex/config.toml and CODEX_HOME are never touched.

Lane map:  codex-ferry=heavy  codex-ferry-flash=flash
EOF
}

cmd_codex() {
  local cx_host="" cx_port="" cx_key="" _wrappers_only=0

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --host)     cx_host="$2"; shift 2 ;;
      --port)     cx_port="$2"; shift 2 ;;
      --key)      cx_key="$2"; shift 2 ;;
      --wrappers) _wrappers_only=1; shift ;;
      --help|-h)  _ferry_codex_usage; return 0 ;;
      *) echo "Unknown option for 'ferry codex': $1"; exit 1 ;;
    esac
  done

  # Host/port: --host wins, else the client profile, read fresh (host-reset.sh
  # may run `ferry codex --wrappers` before/outside a normal CLI boot).
  if [[ -z "$cx_host" || -z "$cx_port" ]]; then
    local prof ph pp
    prof=$(python3 -c "import json, os, sys
try:
    d = json.load(open(os.path.expanduser(sys.argv[1])))
    print(d.get('host') or '', d.get('port') or '')
except Exception:
    pass" "$HOME/.config/ferry/client.json" 2>/dev/null)
    read -r ph pp <<< "$prof" 2>/dev/null
    if [[ -z "$cx_host" ]]; then
      cx_host="${ph:-}"
      if [[ -z "$cx_host" ]]; then
        if (( CLIENT_MODE )); then
          echo "Error: ~/.config/ferry/client.json has no 'host'. Re-run the client"
          echo "bootstrap, or pass --host <mdns-or-ip> explicitly."
          exit 1
        fi
        cx_host="127.0.0.1"
        echo ">>> No --host and no client profile: this is the HOST, so wiring"
        echo "    Codex to its own proxy at http://127.0.0.1:8090."
      fi
    fi
    if [[ -z "$cx_port" ]]; then
      cx_port="$pp"
    fi
  fi
  cx_port="${cx_port:-8090}"

  # Key precedence: --key, else client.json api_key (v1.39.0 device key), else
  # master_key, else CLIENT_MASTER_KEY, else empty (the wrappers send 'local').
  # The label records WHICH source won, for codex.json.
  local cx_key_src=""
  if [[ -n "$cx_key" ]]; then
    cx_key_src="flag"
  else
    local kv
    kv=$(python3 -c "import json, os, sys
try:
    c = json.load(open(os.path.expanduser(sys.argv[1])))
    if c.get('api_key'):
        print('api_key', c['api_key'])
    elif c.get('master_key'):
        print('master_key', c['master_key'])
except Exception:
    pass" "$HOME/.config/ferry/client.json" 2>/dev/null)
    if [[ -n "$kv" ]]; then
      cx_key_src="${kv%% *}"
      cx_key="${kv#* }"
    fi
  fi
  if [[ -z "$cx_key" && -n "${CLIENT_MASTER_KEY:-}" ]]; then
    cx_key="$CLIENT_MASTER_KEY"
    cx_key_src="master_key"
  fi

  _ferry_install_codex_wrappers "$cx_host" "$cx_port" "$cx_key" || return 1
  if (( _wrappers_only )); then
    return 0
  fi

  python3 - "$cx_host" "$cx_port" "$cx_key" "$cx_key_src" "$HOME/.config/ferry/codex.json" <<'PYEOF'
import json, os, sys

host, port, key, src, path = sys.argv[1:6]
path = os.path.expanduser(path)
cfg = {
    "host": host,
    "port": port,
    "base_url": f"http://{host}:{port}/v1",
    "wire_api": "responses",
    "provider": "ferry",
    "env_key": "FERRY_CODEX_KEY",
    "lanes": {
        "codex-ferry": "heavy",
        "codex-ferry-flash": "flash",
    },
}
# Mirrored only when it is a real key ('local'/empty is the keyless default).
# The key's own source label names the field, so a device key is never
# mislabeled as the master.
if key and key != "local":
    label = src if src in ("api_key", "master_key") else (
        "api_key" if key.startswith("fk-") else "master_key")
    cfg["key_source"] = label
    cfg[label] = key
os.makedirs(os.path.dirname(path), exist_ok=True)
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
os.chmod(path, 0o600)
print(f"    Wired codex     -> http://{host}:{port}/v1 (Responses API)")
print("    Lanes: codex-ferry=heavy codex-ferry-flash=flash")
print(f"    Config written: {path}")
PYEOF

  if ! command -v codex >/dev/null 2>&1; then
    echo "    NOTE: Codex isn't installed on this machine yet — wrappers are"
    echo "    in place regardless, so nothing more is needed once it is."
  fi
}

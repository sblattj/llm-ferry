# Local GPU lanes (local-orch + local-sub on one Inkling server, ~16 GB of MLX
# weights) are OPT-IN. This is the single predicate for the persistent opt-in:
# FERRY_LOCAL=1 in the host shell or in ~/.config/ferry/secrets.env (ferry-core
# sources that file at startup, exactly like GEMINI_API_KEY). Only the literal
# value 1 counts; unset, empty, 0 or anything else means off.
_ferry_local_enabled() {
  [[ "${FERRY_LOCAL:-}" == "1" ]]
}


# Dynamic interactive catalog selector querying Gemini API live list
select_model_from_catalog() {
  echo "================================================================="
  echo "               FETCHING LIVE GEMINI MODELS LIST..."
  echo "================================================================="

  # Ensure API key is present
  if [[ -z "${GEMINI_API_KEY:-}" ]]; then
    echo "Error: GEMINI_API_KEY is not set in your environment or ~/.config/ferry/secrets.env."
    echo "Please set GEMINI_API_KEY to access cloud models dynamically."
    echo "Fallback: serving the cloud lanes instead (local GPU lanes are opt-in)."
    LAUNCH_MODE="route"
    return
  fi

  # Call Gemini REST endpoint to grab the active model list
  local raw_models
  if ! raw_models=$(curl -fsS -m 5 "https://generativelanguage.googleapis.com/v1beta/models?key=${GEMINI_API_KEY}" 2>/dev/null); then
    echo "WARNING: Could not connect to Gemini's server to retrieve live list."
    echo "Fallback: serving the cloud lanes instead (local GPU lanes are opt-in)."
    LAUNCH_MODE="route"
    return
  fi

  # Run Python script to parse, filter for generateContent, sort newest models first, and display a menu
  local chosen_model
  chosen_model=$(python3 - "$raw_models" <<'PYEOF'
import json, sys, re

# Read API response
try:
    data = json.loads(sys.argv[1])
except Exception:
    print("__ERROR:Failed to parse response JSON__")
    sys.exit(0)

models_list = data.get("models", [])

# Filter for text/generation models
chat_models = []
for m in models_list:
    name = m.get("name", "")
    # Remove prefix "models/"
    short_name = name.split("/")[-1] if "/" in name else name
    
    # Filter out embedding, semantic, translation, or legacy models
    methods = m.get("supportedGenerationMethods", [])
    if "generateContent" in methods and "embedContent" not in name and "text-embedding" not in name:
        # Match version strings for sorting
        # Prioritize 3.7, 2.0, 1.5, in descending order
        version_weight = 0.0
        if "3.7" in short_name:
            version_weight += 300.0
        elif "2.0" in short_name:
            version_weight += 200.0
        elif "1.5" in short_name:
            version_weight += 100.0
            
        # Give higher priority to flash/pro over experimental/older
        if "pro" in short_name:
            version_weight += 10.0
        elif "flash" in short_name:
            version_weight += 5.0
            
        # Push preview/thinking/experimental variants slightly down relative to stable versions
        if "thinking" in short_name or "preview" in short_name or "experimental" in short_name:
            version_weight -= 2.0
            
        chat_models.append((version_weight, short_name, m.get("displayName", short_name)))

# Sort descending (newest versions first)
chat_models.sort(key=lambda x: x[0], reverse=True)

# Generate list of options
options = []
# Option 1 is the CLOUD lanes (the safe default: Enter, no tty, or a bad number
# all land here). The local GPU lanes below are opt-in: choosing one is explicit.
options.append(("route", "CLOUD LANES - heavy/medium/flash/super-flash via litellm, one endpoint (no GPU weights resident)"))
options.append(("stack", "FULL STACK (opt-in, ~16GB of weights) - cloud lanes + local-orch/local-sub (one Inkling server), one endpoint"))
options.append(("local-orch", "Local GPU Inkling 2 Mini 4-bit only (local-orch lane, APC + DSpark speculative draft)"))

for _, m_id, m_desc in chat_models:
    options.append((f"gemini/{m_id}", f"[Cloud] {m_desc} (gemini/{m_id})"))

# Prompt the user via stderr to keep stdout clean for capturing the output model selection
sys.stderr.write("=================================================================\n")
sys.stderr.write("             LLM-FERRY ACTIVE MODEL CATALOG (NEWEST FIRST)\n")
sys.stderr.write("=================================================================\n")
for idx, (m_id, label) in enumerate(options, 1):
    sys.stderr.write(f"  {idx}) {label}\n")
sys.stderr.write("=================================================================\n")
sys.stderr.write(f"Select a lane to launch (1-{len(options)}) [Default: 1 = cloud lanes]: ")
sys.stderr.flush()

try:
    # Read response directly from /dev/tty
    with open("/dev/tty", "r") as tty:
        choice_str = tty.readline().strip()
    choice = int(choice_str) if choice_str else 1
except Exception:
    choice = 1

if choice < 1 or choice > len(options):
    choice = 1

selected_id = options[choice - 1][0]
print(selected_id)
PYEOF
)

  if [[ "$chosen_model" == "stack" || "$chosen_model" == "local" \
     || "$chosen_model" == "local-orch" || "$chosen_model" == "local-sub" ]]; then
    LAUNCH_MODE="$chosen_model"
  elif [[ "$chosen_model" == "route" ]]; then
    LAUNCH_MODE="route"
  elif [[ "$chosen_model" == "__ERROR:"* ]]; then
    echo "Error parsing live models. Falling back to the cloud lanes (local GPU lanes are opt-in)."
    LAUNCH_MODE="route"
  else
    LAUNCH_MODE="cloud"
    CLOUD_MODEL="$chosen_model"
    CLOUD_PROVIDER="$(_ferry_cloud_provider "$CLOUD_MODEL")"
  fi
}

# --- Single-model passthrough: which provider, and which key does it need? ---
# `--cloud` / `--model` run a BARE litellm on one model id, so the provider is
# whatever prefixes that id — there is no route config to look it up in. These
# used to be hardcoded to gemini, which meant `ferry serve --model zai/...`
# still demanded GEMINI_API_KEY and refused to start without it.
_ferry_cloud_provider() {
  print -r -- "${1%%/*}"
}

# Empty result = no preflight check (a provider we don't know the key name for;
# litellm will say so itself rather than us guessing wrong and blocking a start).
_ferry_cloud_key_var() {
  case "$1" in
    gemini)       print -r -- "GEMINI_API_KEY" ;;
    openrouter)   print -r -- "OPENROUTER_API_KEY" ;;
    zai)          print -r -- "GLM_API_KEY" ;;
    fireworks_ai) print -r -- "FIREWORKS_API_KEY" ;;
    anthropic)    print -r -- "ANTHROPIC_API_KEY" ;;
    openai)       print -r -- "OPENAI_API_KEY" ;;
    *)            print -r -- "" ;;
  esac
}

# ---- Stack helpers ---------------------------------------------------------
# `ferry up --with-local` (or FERRY_LOCAL=1) runs the STACK: litellm on $PORT is the
# ONE door clients use, and it fans out to the cloud lanes plus the MLX servers
# on internal ports. A plain `ferry up` serves the cloud lanes only.
# These helpers exist so the stack and the single-lane flags launch MLX the same
# way — one launch line, one governor, no drift between them.

# _ferry_free_port <port> — stop whatever is holding <port> so a lane can bind it.
# POLLS for the port to actually clear rather than sleeping a fixed second: a
# server that is shutting down releases its listener before the process exits,
# and a fixed sleep either wastes time or races (see _ferry_reset_log).
_ferry_free_port() {
  local p="$1" waited=0
  if lsof -nP -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1; then
    echo ">>> Port $p is already in use. Stopping conflicting server..."
    lsof -ti tcp:"$p" | xargs kill -9 2>/dev/null || true
    while (( waited < 10 )); do
      lsof -nP -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1 || return 0
      sleep 1
      waited=$(( waited + 1 ))
    done
    echo ">>> WARNING: port $p still held after ${waited}s — the bind below may fail."
  fi
}

# _ferry_reset_log <path> — hand the next lane a FRESH log inode.
#
# Why unlink instead of truncating with `>`: a server that is shutting down keeps
# writing (uvicorn's "Application shutdown complete", "Finished server process")
# from an fd whose offset is already tens of KB in. If the launch truncates that
# same inode to zero first, those straggler writes land at the OLD offset and
# punch a SPARSE HOLE of NUL bytes, restoring the file's size — while the newly
# launched process, holding its own offset-0 fd, writes underneath the hole and
# never reaches EOF. The log's mtime then ticks on every request while its SIZE
# never moves, and ferry-log-shipper — which attaches at EOF — sits forever past
# everything being written and ships nothing. Observability goes dark with every
# process still healthy. (Hit 2026-08-26 restarting the route proxy: a 91,956-byte
# log pinned at exactly 91,956 bytes for 20 minutes of live traffic.)
#
# Unlinking severs the two writers completely: the straggler keeps its now-nameless
# inode (reclaimed when it closes), and the launch below creates a brand-new one.
# ferry-log-shipper already treats a new inode as a rotation and re-reads from zero.
_ferry_reset_log() {
  local log="$1"
  [[ -n "$log" ]] || return 0
  mkdir -p "${log:h}" 2>/dev/null || true
  rm -f "$log" 2>/dev/null || true
}

# _ferry_stop_litellm [port] — stop the litellm proxy and WAIT for it to exit.
# With a port, only the proxy serving THAT port is reaped, so `ferry up --port 8099`
# never takes down a lane someone else is using on :8090. With no argument (cmd_down)
# every litellm this CLI launches is reaped.
#
# The wait is the point. litellm drops its listener seconds before its last log
# write, so a port check alone reports "free" while the process is still writing —
# and the launch that follows then truncates that log underneath it (see
# _ferry_reset_log). Callers run this BEFORE touching the log path.
# ── The lane-catalogue front ─────────────────────────────────────────────────
# litellm advertises EVERY deployment on /v1/models, fallback hops included, and
# offers no way to hide one (`hidden` is honoured for model_group_alias only —
# see front/ferry_front.py). A client that picks a hop out of that list gets a
# single provider with no failover behind it.
#
# So the config-driven launches serve litellm's own app through a thin ASGI
# wrapper that trims the listing to the lanes marked `model_info: {public: true}`.
# It is NOT a second process and NOT a reverse proxy: same interpreter, same app,
# and every request that is not the model listing is handed to litellm untouched,
# so nothing sits between a client and a streamed token.
#
# The `--model` launch has no config to read markers from and stays on the CLI.

# The interpreter that owns litellm. `litellm` is installed as a uv tool, so its
# venv python is the only one that can import litellm AND uvicorn.
_ferry_front_python() {
  local bin real py
  bin="$(command -v litellm 2>/dev/null)" || return 1
  [[ -n "$bin" ]] || return 1
  real="$(python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$bin" 2>/dev/null)" || return 1
  py="${real:h}/python"
  [[ -x "$py" ]] || return 1
  print -r -- "$py"
}

# Start the filtered front. Returns non-zero WITHOUT starting anything if the
# front is unusable, so the caller can fall back to the plain CLI: a visible
# fallback hop is a wart, a dead endpoint is an outage.
#
# Workers: litellm's benchmark guidance is one uvicorn worker per CPU (2 -> 4
# instances halved median latency, P95 630ms -> 150ms), but a LAN host serving
# a handful of agentic clients needs only a small pool — default 4, override
# with FERRY_WORKERS=N (1 for the old single-process shape). 2 halves the idle
# memory but makes the first word wait longer from 8 streams at once: measured
# in docs/deep-dives.md, "Fewer front door workers". ferry_front.py
# sets PROMETHEUS_MULTIPROC_DIR when workers > 1 so /metrics still aggregates
# (litellm 1.97.0 mounts a MultiProcessCollector when the env var is set);
# without it each worker would answer a scrape with only its own counters and
# the litellm_* dashboards would undercount by ~1/N.
FERRY_FRONT_WORKERS="${FERRY_WORKERS:-4}"
_ferry_launch_front() {
  local config="$1" port="$2" log="$3" workers="${4:-$FERRY_FRONT_WORKERS}" py front
  front="$APP_DIR/front/ferry_front.py"
  [[ -f "$front" ]] || return 1
  py="$(_ferry_front_python)" || return 1
  "$py" -c 'import uvicorn, yaml, litellm' >/dev/null 2>&1 || return 1
  # FERRY_EVENTS arms the front door's event tap (front/ferry_front.py
  # tap_enabled()), which is what ferry dash's LIVE TRAFFIC panel reads.
  # Nothing else in the launch path set it, so the panel could show "tap
  # armed" with an empty file forever. It is fail-open and the writes ride a
  # bounded queue off the response path, so on-by-default costs nothing.
  export FERRY_EVENTS="${FERRY_EVENTS:-1}"
  # The local server's --max-kv-size, so GET /v1/ferry/info can tell a peer the
  # window. FERRY_LOCAL_PEER_CAP passes through only when the caller set it.
  # LOCAL_ORCH_PEER_WINDOW, when set, reports a smaller window than the server's.
  export FERRY_LOCAL_WINDOW="${LOCAL_ORCH_PEER_WINDOW:-$LOCAL_ORCH_MAX_KV}"
  # Exposure control is the master key, not the bind; Tailscale serve fronts this port.
  nohup "$py" "$front" \
    --config "$config" \
    --port "$port" \
    --host 0.0.0.0 \
    --workers "$workers" >> "$log" 2>&1 & disown
  return 0
}

# litellm's ChatGPT provider PREPENDS its own "you are Codex in the Codex CLI"
# prompt to every request's instructions, ahead of the client's system prompt.
# CHATGPT_DEFAULT_INSTRUCTIONS replaces it (read per request).
#
# ferry_front.py resolves and exports this itself — see
# front/ferry_front.py resolve_chatgpt_instructions() for the full rationale and
# precedence. This mirror exists ONLY for the plain `litellm` CLI launches
# below, which never load that module. Deliberately NOT called before
# _ferry_launch_front: the front reports where its prompt came from, and a
# pre-export here would make every launch log say "operator env".
_ferry_export_chatgpt_instructions() {
  # `#` as a repetition operator (the ends-only trims below) is an extended_glob
  # feature and SILENTLY no-ops without it; local_options restores on return.
  setopt local_options extended_glob
  local f text sentinel override operator
  # Trimmed at the ENDS only, exactly like the Python resolver's str.strip():
  # interior whitespace belongs to a path, and "o f f" is not the opt-out.
  override="${${${FERRY_CHATGPT_INSTRUCTIONS:-}##[[:space:]]#}%%[[:space:]]#}"
  sentinel="${(L)override}"
  [[ "$sentinel" == "off" ]] && return 0
  # litellm reads `getenv(...) or DEFAULT`, so an all-whitespace value is NOT
  # the operator having decided anything — same .strip() test as the resolver,
  # or the model would get three spaces as its entire preamble.
  operator="${CHATGPT_DEFAULT_INSTRUCTIONS:-}"
  [[ -n "${operator//[[:space:]]/}" ]] && return 0
  local -a candidates=()
  # A leading ~ in a VALUE is not expanded by the shell (and `${~var}` only
  # arms globbing), so do the one case expanduser() does on the Python side.
  [[ "$override" == "~" ]] && override="$HOME"
  [[ "$override" == "~/"* ]] && override="$HOME/${override#\~/}"
  [[ -n "$override" ]] && candidates+=("$override")
  candidates+=("$HOME/.config/ferry/chatgpt-instructions.txt")
  candidates+=("$APP_DIR/front/chatgpt-instructions.txt")
  for f in "${candidates[@]}"; do
    # -r alone is TRUE for a directory, and `$(<dir)` then spills
    # "error when reading ...: is a directory" onto ferry's stderr; the Python
    # side swallows the same case (IsADirectoryError is an OSError).
    [[ -f "$f" && -r "$f" ]] || continue
    text="$(<"$f")"
    # A blank file must never become an empty override: litellm treats "" as
    # unset and falls straight back to the Codex prompt.
    [[ -n "${text//[[:space:]]/}" ]] || continue
    export CHATGPT_DEFAULT_INSTRUCTIONS="$text"
    return 0
  done
  return 0
}

_ferry_stop_litellm() {
  local port="${1:-}" waited=0 pat label
  if [[ -n "$port" ]]; then
    pat="(litellm|ferry_front\.py) .*--port ${port}( |$)"
    label="the litellm proxy on :$port"
  else
    pat="(litellm --(config|model) |ferry_front\.py --config )"
    label="every litellm proxy"
  fi

  pgrep -f "$pat" >/dev/null 2>&1 || return 0
  echo ">>> Stopping $label and waiting for it to exit..."
  pkill -f "$pat" 2>/dev/null || true
  while (( waited < 15 )); do
    pgrep -f "$pat" >/dev/null 2>&1 || return 0
    sleep 1
    waited=$(( waited + 1 ))
  done
  echo ">>> WARNING: $label still running after ${waited}s — forcing."
  pkill -9 -f "$pat" 2>/dev/null || true
  sleep 1
}

# _ferry_launch_local_ondemand <label> <port> <backend_port> <log> <backend_log>
#                              <model> <draft|""> <kv_bits> <max_kv> <max_seqs> <apc_blocks> [draft_block]
#                              [checkpoint_entries] [checkpoint_interval] [apc_memory_gb]
#                              [bin_dir] [name] [ram_gb] [guard_dir] [budget_gb]
# Put the local lane on <port> ON DEMAND (#8). What starts now is a small
# stdlib supervisor (front/ferry_local_ondemand.py) that holds no model: the
# first inference request makes it start mlx_vlm.server on the INTERNAL
# <backend_port>, wait (bounded, $LOCAL_START_TIMEOUT) for the weights, and
# proxy; $LOCAL_IDLE_SECS with nothing in flight stops the server and frees its
# ~16 GB. Probes (/v1/models, /health) never load the model. The server runs
# under a guard tied to the supervisor by a pipe, so it cannot outlive it, even
# on SIGKILL. Every governor flag is conditional, so passing "" for one drops
# it from the server's command line rather than sending an empty value.
# A non-empty bin_dir runs "$bin_dir/mlx_vlm.server" (a model that needs
# another mlx-vlm); a non-empty guard_dir adds the memory guard flags (--name,
# --ram-gb, --ram-budget-gb) so the local models share one guard that keeps
# one of them loaded at a time.
_ferry_launch_local_ondemand() {
  local label="$1" port="$2" backend_port="$3" log="$4" backend_log="$5"
  local model="$6" draft="$7" kv_bits="$8" max_kv="$9" max_seqs="${10}" apc_blocks="${11}" draft_block="${12:-}"
  local ckpt_entries="${13:-}" ckpt_interval="${14:-}" apc_mem_gb="${15:-}"
  local bin_dir="${16:-}" name="${17:-}" ram_gb="${18:-}" guard_dir="${19:-}" budget="${20:-}"
  local py
  py="$(command -v python3 2>/dev/null)" || py=""
  if [[ -z "$py" ]]; then
    echo "Error: python3 is missing; the local lane's on-demand supervisor needs it."
    return 1
  fi

  # Internal backend behind the supervisor: loopback bind is all it needs.
  # Binding 0.0.0.0 exposed unauthenticated inference to the LAN.
  local mlargs=(
    --model "$model"
    --host 127.0.0.1
    --port "$backend_port"
  )
  [[ -n "$draft" ]]    && mlargs+=(--draft-model "$draft")
  # The drafter's own config carries a block size, but the measured best for
  # the local lane differs from it, so it is passed explicitly. Only with a draft.
  [[ -n "$draft" && -n "$draft_block" ]] && mlargs+=(--draft-block-size "$draft_block")
  [[ -n "$kv_bits" ]]  && mlargs+=(--kv-bits "$kv_bits")
  [[ -n "$max_kv" ]]   && mlargs+=(--max-kv-size "$max_kv")
  [[ -n "$max_seqs" ]] && mlargs+=(--max-num-seqs "$max_seqs")
  local server="mlx_vlm.server"
  [[ -n "$bin_dir" ]] && server="$bin_dir/mlx_vlm.server"
  local -a guardargs=()
  if [[ -n "$guard_dir" ]]; then
    guardargs=(--name "$name" --ram-guard-dir "$guard_dir" --ram-gb "$ram_gb" --ram-budget-gb "$budget")
  fi

  echo ">>> [$label] $model  (on demand)"
  echo "        port   :$port -> mlx_vlm.server on 127.0.0.1:$backend_port when a request arrives"
  echo "        idle   stops after ${LOCAL_IDLE_SECS}s with nothing in flight (FERRY_LOCAL_IDLE_SECS)"
  echo "        start  bounded at ${LOCAL_START_TIMEOUT}s (FERRY_LOCAL_START_TIMEOUT)"
  echo "        draft=${draft:-none}${draft:+ block=${draft_block:-model default}}  KV gov kv-bits=${kv_bits:-off} max-kv=${max_kv:-off} seqs=${max_seqs:-off} apc-blocks=${apc_blocks:-off}"
  echo "        snapshots slots=${ckpt_entries:-default} interval=${ckpt_interval:-default} memory-gb=${apc_mem_gb:-default}"
  [[ -n "$bin_dir" ]]   && echo "        bin    $server"
  [[ -n "$guard_dir" ]] && echo "        memory ${ram_gb} GB of a ${budget} GB budget shared through $guard_dir"
  echo "        log    $log (supervisor), $backend_log (server)"
  _ferry_free_port "$backend_port"
  _ferry_reset_log "$log"
  _ferry_reset_log "$backend_log"
  # A subshell, so this model's APC_* never reach the caller or the next
  # model's launch. `&!` backgrounds and disowns in one step (a bare `disown`
  # finds no job in a subshell and fails, which errexit would turn fatal).
  (
    # APC is env-driven, not a flag. The supervisor, its guard and the server all
    # inherit this env, so the pool size reaches the server whenever it starts.
    export APC_ENABLED=1
    [[ -n "$apc_blocks" ]] && export APC_NUM_BLOCKS="$apc_blocks"
    # Snapshot slots, the in-between snapshot interval (0 = off) and the snapshot
    # memory limit (LOCAL_ORCH_CHECKPOINT_* in ferry-core.zsh). Empty keeps
    # mlx-vlm's own default.
    [[ -n "$ckpt_entries" ]]  && export APC_CHECKPOINT_ENTRIES="$ckpt_entries"
    [[ -n "$ckpt_interval" ]] && export APC_CHECKPOINT_INTERVAL_TOKENS="$ckpt_interval"
    [[ -n "$apc_mem_gb" ]]    && export APC_MEMORY_MAX_GB="$apc_mem_gb"
    nohup "$py" "$APP_DIR/front/ferry_local_ondemand.py" \
      --port "$port" \
      --backend-port "$backend_port" \
      --idle-secs "$LOCAL_IDLE_SECS" \
      --start-timeout "$LOCAL_START_TIMEOUT" \
      --model-id "$model" \
      --backend-log "$backend_log" \
      --marker ferry-local-ondemand-marker \
      "${guardargs[@]}" \
      -- "$server" "${mlargs[@]}" >> "$log" 2>&1 &!
  )
}

# _ferry_wait_http <url> <label> [timeout-seconds] [mode]
# Poll until <url> answers, so `ferry up` reports REAL readiness instead of
# "launched". Returns 1 on timeout; callers tolerate that (the lane keeps
# coming up in the background). The local lane waits on the on-demand
# supervisor's /ferry/local, which is up in well under a second; the model
# itself loads on the first request, and the supervisor (not this wait) holds
# that request until mlx_vlm's /health says the weights are resident. Current
# mlx_vlm answers /v1/models BEFORE the weights load, so a 200 there is not a
# warm-lane signal.
#
# mode (default "content"):
#   content   — only a 2xx counts. The local lane's /ferry/local wait uses
#               this mode (the supervisor is loopback-only, never
#               authenticated).
#   readiness — process-up is the question, so a 401 also counts as READY
#               ("up, but gated by auth"): v1.22.0 can put the front door
#               behind general_settings.master_key, and a readiness wait must
#               not then report a healthy proxy as never-ready. The front
#               door's own wait uses the public /health/liveliness route and
#               readiness mode, so it holds either way.
# When LITELLM_MASTER_KEY is set (host shell or secrets.env via ferry-core) it
# is presented on every probe; unset means no header at all, so keyless LAN
# installs probe exactly as they did before.
_ferry_wait_http() {
  local url="$1" label="$2" timeout="${3:-600}" mode="${4:-content}" waited=0 code
  _ferry_colors
  local -a hdr=()
  [[ -n "${LITELLM_MASTER_KEY:-}" ]] && hdr=(-H "Authorization: Bearer $LITELLM_MASTER_KEY")
  while (( waited < timeout )); do
    code="$(curl -sS -m 3 -o /dev/null -w '%{http_code}' "${hdr[@]}" "$url" 2>/dev/null || true)"
    if [[ "$code" == 2* ]]; then
      echo ">>> [$label] ${C_GREEN}READY${C_RESET} (${waited}s)"
      return 0
    fi
    if [[ "$mode" == "readiness" && "$code" == "401" ]]; then
      echo ">>> [$label] ${C_GREEN}READY${C_RESET} (${waited}s) — up; answering 401 (master_key auth on)"
      return 0
    fi
    sleep 3
    waited=$(( waited + 3 ))
    (( waited % 15 == 0 )) && echo "    [$label] loading... ${waited}s"
  done
  echo ">>> [$label] ${C_YELLOW}NOT READY${C_RESET} after ${timeout}s - still loading, or check its log."
  return 1
}

# _ferry_require_route_config — set FERRY_ROUTE_CONFIG, seeding it from the
# shipped template on first run (then exiting so keys can be filled in first).
# NOT a command-substitution helper on purpose: `exit` has to end `ferry up`,
# which it cannot do from inside a $(...) subshell.
_ferry_require_route_config() {
  FERRY_ROUTE_CONFIG="$DEFAULT_ROUTE_CONFIG"
  if [[ ! -f "$FERRY_ROUTE_CONFIG" ]]; then
    mkdir -p "$(dirname "$FERRY_ROUTE_CONFIG")"
    if [[ -f "$ROUTE_TEMPLATE" ]]; then
      cp "$ROUTE_TEMPLATE" "$FERRY_ROUTE_CONFIG"
      echo ">>> Seeded route config from template:"
      echo "    $FERRY_ROUTE_CONFIG"
      echo "    Edit it (set your model ids), export the keys it references"
      echo "    (e.g. OPENROUTER_API_KEY), then re-run."
      exit 0
    fi
    echo "Error: No route config at $FERRY_ROUTE_CONFIG and no template at $ROUTE_TEMPLATE."
    exit 1
  fi
  _ferry_check_fleet_policy "$FERRY_ROUTE_CONFIG"
}

# _ferry_check_fleet_policy <config> — refuse a route config in which the
# domestic fleet can reach a Chinese model/provider (directly, or through a
# fallback or model_group_alias). Runs in zsh BEFORE any launch: the front's
# failure falls back to plain litellm, so a guard inside ferry_front.py alone
# could be skipped. In cmd_reload this runs before _ferry_stop_litellm, so a
# refusal leaves the running proxy untouched. Like its caller it `exit`s, so it
# is not command-substitution safe. If no python with PyYAML is found it
# refuses: a policy that cannot be verified is not passed.
_ferry_check_fleet_policy() {
  local config="$1" py="" out="" rc=0
  py="$(_ferry_front_python 2>/dev/null)" || py=""
  if [[ -z "$py" ]]; then
    if command -v python3 >/dev/null 2>&1 && python3 -c 'import yaml' >/dev/null 2>&1; then
      py="python3"
    else
      echo "Error: cannot verify the domestic-fleet policy for $config: no python with PyYAML found."
      echo "       Run: ferry install   (installs litellm, whose venv python is used)"
      exit 1
    fi
  fi
  out="$("$py" "$APP_DIR/front/ferry_fleet_guard.py" "$config" 2>&1)" || rc=$?
  if (( rc != 0 )); then
    print -r -- "$out"
    exit 1
  fi
  return 0
}

# _ferry_warn_missing_keys — warn (never hard-fail) about unset keys the route
# config IN USE ($FERRY_ROUTE_CONFIG) actually references. A lane whose key is
# missing 401s; the others are fine. DERIVED from the config, not hardcoded:
# every LIVE `api_key: os.environ/VAR` line is collected via one grep pass,
# paired with the `model_name:` of the deployment block it falls under, so a
# lane rename or a new/retired lane never leaves this warning naming a stale
# var. Comment lines are stripped FIRST (`^\s*#`): operators keep commented-out
# example blocks (e.g. a `# - model_name: heavy-fallback` template leftover)
# around, and those reference vars no live lane needs and would mislabel the
# next real lane if left in the grep. If the config can't be read, print
# nothing (there's nothing to derive from).
_ferry_warn_missing_keys() {
  [[ -n "${FERRY_ROUTE_CONFIG:-}" && -f "$FERRY_ROUTE_CONFIG" ]] || return 0

  local -A lanes_for_var
  local lane="" line var
  while IFS= read -r line; do
    if [[ "$line" == *model_name:* ]]; then
      lane="${line#*model_name: }"
      lane="${lane%%[[:space:]]*}"
    elif [[ "$line" == *api_key:*os.environ/* ]]; then
      var="${line#*os.environ/}"
      var="${var%%[[:space:]]*}"
      if [[ -n "$lane" ]]; then
        lanes_for_var[$var]="${lanes_for_var[$var]:+${lanes_for_var[$var]}, }$lane"
      fi
    fi
  done < <(grep -vE '^[[:space:]]*#' "$FERRY_ROUTE_CONFIG" \
           | grep -E 'model_name:|api_key:.*os\.environ/')

  local missing=() var2
  for var2 in "${(ok)lanes_for_var[@]}"; do
    if [[ -z "${(P)var2:-}" ]]; then
      missing+=("$var2 (lanes: ${lanes_for_var[$var2]})")
    fi
  done
  if (( ${#missing[@]} > 0 )); then
    echo ">>> WARNING: these env vars are unset; lanes that need them will 401:"
    for m in "${missing[@]}"; do echo "      - $m"; done
    echo "    Export them in your shell or ~/.config/ferry/secrets.env."
  fi
}

cmd_up() {
  if (( CLIENT_MODE )); then
    echo "Error: Command 'ferry up' is only available on the LLM-Ferry Host Mac."
    exit 1
  fi

  # Default: the CLOUD lanes only. The local GPU lanes start only on an explicit
  # opt-in: --with-local / -a / --all / --stack, a single-lane flag, -i choosing
  # one, or FERRY_LOCAL=1 (env or ~/.config/ferry/secrets.env).
  local LAUNCH_MODE="route"
  local local_off_banner=0
  if _ferry_local_enabled; then
    LAUNCH_MODE="stack"
  else
    local_off_banner=1
  fi
  local CLOUD_PROVIDER=""
  local CLOUD_MODEL=""
  local target_port="$PORT"
  local port_given=0
  local skip_catalog=0

  # No arguments = the default above (cloud lanes; the full stack only when
  # FERRY_LOCAL=1). The interactive catalog, which used to be the no-arg
  # default, now lives behind -i.
  if [[ $# -eq 0 ]]; then
    skip_catalog=1
  fi
  
  if (( ! skip_catalog )); then
    while [[ $# -gt 0 ]]; do
      case "$1" in
        -a|--all|--stack|--with-local)
          # Explicit opt-in to the local GPU lanes: cloud + all three MLX lanes.
          LAUNCH_MODE="stack"
          skip_catalog=1
          shift
          ;;
        -l|--local|--local-orch)
          # The local ORCHESTRATOR lane alone on the target port.
          LAUNCH_MODE="local-orch"
          skip_catalog=1
          shift
          ;;
        -s|--sub|--local-sub)
          # The local SUBAGENT lane alone on the target port. Same server as
          # --local-orch since v1.55.0 (one local model), kept so the flag works.
          LAUNCH_MODE="local-sub"
          skip_catalog=1
          shift
          ;;
        --local-schematron)
          # Retired in v1.55.0: Inkling 2 Mini is the host's only local model,
          # and the `schematron` lane runs off-box. Say so instead of "Unknown
          # option", so an old muscle-memory command explains itself.
          echo "Error: --local-schematron was retired in v1.55.0 (Inkling 2 Mini is the only local model)."
          echo "       The \`schematron\` lane now runs off-box (OpenRouter schematron-v2-turbo):"
          echo "         ferry up                # the stack serves it on :$PORT"
          echo "         ferry up --schematron   # its own door on :$SCHEMATRON_PORT"
          exit 1
          ;;
        -o|--orch)
          # `--orch` predates the lane split. There is one local model now, so it
          # means the same as --local-orch; say which model, so a muscle-memory
          # invocation is not silently redefined.
          echo ">>> Note: the local lane serves $LOCAL_MODEL_ORCH (local-orch and local-sub share it)."
          LAUNCH_MODE="local-orch"
          skip_catalog=1
          shift
          ;;
        -i|--interactive)
          select_model_from_catalog
          skip_catalog=1
          shift
          ;;
        -c|--cloud)
          LAUNCH_MODE="cloud"
          CLOUD_MODEL="$DEFAULT_CLOUD_MODEL"
          CLOUD_PROVIDER="$(_ferry_cloud_provider "$CLOUD_MODEL")"
          skip_catalog=1
          shift
          ;;
        -r|--route)
          LAUNCH_MODE="route"
          skip_catalog=1
          shift
          ;;
        --schematron)
          # The extraction lane ALONE on its OWN door (default :$SCHEMATRON_PORT):
          # a scraper workload runs alongside — or instead of — the main stack,
          # and :$PORT is never touched. The default port applies only when the
          # operator has not already passed -p, so both flag orders behave.
          LAUNCH_MODE="schematron"
          (( port_given )) || target_port="$SCHEMATRON_PORT"
          skip_catalog=1
          shift
          ;;
        -m|--model)
          LAUNCH_MODE="cloud"
          CLOUD_MODEL="$2"
          skip_catalog=1
          CLOUD_PROVIDER="$(_ferry_cloud_provider "$CLOUD_MODEL")"
          shift 2
          ;;
        -p|--port)
          target_port="$2"
          port_given=1
          shift 2
          ;;
        *)
          echo "Unknown option: $1"
          usage
          ;;
      esac
    done
  fi

  # Stop the previous proxy and any conflicting server on the target port, and WAIT
  # for both to be gone. Order matters: reap litellm by name FIRST (it releases the
  # listener before it finishes writing its log), then clear whatever else holds the
  # port. Doing only the port check lets a still-shutting-down litellm survive into
  # the launch below and corrupt the fresh log — see _ferry_reset_log.
  # A bad LOCAL_EXTRA_MODELS config stops `ferry up` here, before anything
  # running is touched, so a typo never takes the door down.
  if [[ "$LAUNCH_MODE" == "stack" && -n "${LOCAL_EXTRA_MODELS:-}" ]]; then
    _ferry_local_models_check || exit 1
  fi
  _ferry_stop_litellm "$target_port"
  if [[ "$LAUNCH_MODE" == "schematron" ]]; then
    # A COMPANION door: its port is nobody's by default, so anything still
    # holding it after the by-name reap above is NOT ferry's — refuse rather
    # than kill -9 it the way the main-door modes do (_ferry_free_port).
    # Silently reaping an unknown listener on a port the operator never
    # promised ferry is a different risk class than recycling :$PORT.
    if lsof -nP -iTCP:"$target_port" -sTCP:LISTEN >/dev/null 2>&1; then
      echo "Error: port $target_port is held by a process that is not a ferry proxy."
      echo "       'ferry up --schematron' runs beside the main stack and refuses to"
      echo "       kill unknown listeners. Free the port, or pick another:"
      echo "         ferry up --schematron -p <port>"
      exit 1
    fi
  else
    _ferry_free_port "$target_port"
  fi

  # Port-accurate cloud/route log name (the global CLOUD_LOG is pinned to the default port).
  local cloud_log="$LOG_DIR/cloud-proxy-$target_port.log"

  # ── Shared guard for every lane that needs the GPU ───────────────────────
  # Local GPU serving is Apple MLX — macOS / Apple Silicon only. In STACK mode a
  # non-Mac degrades to the cloud lanes rather than failing outright, because the
  # cloud half of the stack is perfectly servable on Linux.
  # The schematron door is NOT in this guard: its one lane runs off-box since
  # v1.55.0, so it needs no GPU and serves on Linux too.
  if [[ "$LAUNCH_MODE" == "stack" || "$LAUNCH_MODE" == local-* ]]; then
    if (( ! IS_MAC )); then
      if [[ "$LAUNCH_MODE" == "stack" ]]; then
        echo ">>> Local GPU lanes need Apple MLX (macOS / Apple Silicon only)."
        echo "    Serving the CLOUD lanes only (orch + flash) — same endpoint, two lanes."
        LAUNCH_MODE="route"
      else
        echo "Error: local GPU serving uses Apple MLX (macOS / Apple Silicon only)."
        echo "       On Linux, serve a cloud / OpenAI-compatible endpoint instead:"
        echo "         ferry up --route        # multiple models from litellm.yaml"
        echo "         ferry up --cloud        # default Gemini model"
        echo "         ferry up --model <id>   # any LiteLLM model string"
        exit 1
      fi
    elif ! command -v mlx_vlm.server >/dev/null 2>&1; then
      echo "Error: 'mlx_vlm.server' is missing. Run: ferry install"
      exit 1
    fi
  fi

  if [[ "$LAUNCH_MODE" == "stack" ]]; then
    # ── THE STACK: one door, eight lanes, one MLX server ──────────────────────
    #   litellm on $target_port  ->  heavy        (cloud: GPT-6 Astra, ChatGPT subscription, Sol fallback)
    #                            ->  medium       (cloud: GPT-5.6 Terra, ChatGPT subscription, OpenRouter Terra fallback)
    #                            ->  flash        (cloud: GPT-5.6 Luna via OpenRouter, Gemini/Terra fallbacks)
    #                            ->  super-flash  (cloud: Gemini Flash Latest via OpenRouter, Gemini-only; no model fallback)
    #                            ->  schematron   (cloud: OpenRouter schematron-v2-turbo, HTML→JSON extraction; no fallback)
    #                            ->  schematron-cloud (cloud: the same model under its v1.36.0 name; never a fallback)
    #                            ->  local-orch + local-sub (ONE MLX on :$LOCAL_ORCH_PORT)
    # The MLX port is INTERNAL plumbing: clients only ever talk to
    # $target_port, and the lane names there are the contract they bind to.
    if ! command -v litellm >/dev/null 2>&1; then
      echo "Error: 'litellm' is missing. Run: ferry install"
      exit 1
    fi
    _ferry_require_route_config
    _ferry_warn_missing_keys

    echo "================================================================="
    echo "   FERRY STACK — eight lanes, one endpoint"
    echo "================================================================="
    echo "   heavy        cloud   GPT-6 Astra (ChatGPT subscription), Sol fallback"
    echo "   medium       cloud   GPT-5.6 Terra (ChatGPT subscription), OpenRouter Terra fallback"
    echo "   flash        cloud   GPT-5.6 Luna (OpenRouter), Gemini/Terra fallbacks"
    echo "   super-flash  cloud   Gemini Flash Latest (OpenRouter), Gemini-only; no model fallback"
    echo "   schematron   cloud   OpenRouter schematron-v2-turbo (HTML→JSON); no fallback"
    echo "   schematron-cloud  cloud  same model, kept name; never a fallback"
    echo "   local-orch   GPU     $LOCAL_MODEL_ORCH (+ DSpark draft), loaded on demand"
    echo "   local-sub    GPU     same server as local-orch"
    if [[ -n "${LOCAL_EXTRA_MODELS:-}" ]]; then
      _ferry_local_banner_lines
    fi
    echo "================================================================="

    _ferry_free_port "$LOCAL_ORCH_PORT"

    # The local lane is ON DEMAND (#8): only its supervisor starts here, no
    # weights. The first local-orch/local-sub request loads the model (tens of
    # seconds cold), and it unloads after $LOCAL_IDLE_SECS idle.
    # With LOCAL_EXTRA_MODELS set, local-orch and every extra model run under
    # one memory guard (ferry-local-models.zsh); empty keeps this launch as is.
    if [[ -n "${LOCAL_EXTRA_MODELS:-}" ]]; then
      _ferry_local_start_all || exit 1
    else
      _ferry_launch_local_ondemand "local-orch" "$LOCAL_ORCH_PORT" "$LOCAL_ORCH_BACKEND_PORT" \
        "$LOCAL_ONDEMAND_LOG" "$LOCAL_ORCH_LOG" \
        "$LOCAL_MODEL_ORCH" "$LOCAL_DRAFT_ORCH" \
        "$LOCAL_ORCH_KV_BITS" "$LOCAL_ORCH_MAX_KV" "$LOCAL_ORCH_MAX_SEQS" "$LOCAL_ORCH_APC_BLOCKS" \
        "$LOCAL_DRAFT_BLOCK_ORCH" \
        "$LOCAL_ORCH_CHECKPOINT_ENTRIES" "$LOCAL_ORCH_CHECKPOINT_INTERVAL" "$LOCAL_ORCH_APC_MEMORY_GB"
    fi

    # litellm does NOT probe its backends at boot, so the front door comes up
    # right away. A local-orch/local-sub call while the model is unloaded waits
    # for the supervisor to load it (bounded); the cloud lanes never wait.
    echo ">>> [front] litellm --config $FERRY_ROUTE_CONFIG"
    echo "        port   :$target_port"
    echo "        workers:$FERRY_FRONT_WORKERS"
    echo "        log    $cloud_log"
    _ferry_reset_log "$cloud_log"
    if ! _ferry_launch_front "$FERRY_ROUTE_CONFIG" "$target_port" "$cloud_log"; then
      echo "        note: catalogue filter unavailable — serving litellm directly"
      echo "              (/v1/models will advertise the fallback hops too)"
      _ferry_export_chatgpt_instructions
      nohup litellm \
        --config "$FERRY_ROUTE_CONFIG" \
        --port "$target_port" \
        --num_workers "$FERRY_FRONT_WORKERS" \
        --host 0.0.0.0 >> "$cloud_log" 2>&1 & disown
    fi

    echo ">>> Waiting for the front door and the local lane's supervisor..."
    # Front door: pure readiness, so probe the public liveliness route (it stays
    # public under master_key) and let readiness mode accept a 401 as "up" for
    # any litellm that gates it anyway. The local lane is probed on its
    # supervisor's /ferry/local status route, which answers without loading
    # the model (the model loads on the first request, not here).
    _ferry_wait_http "http://127.0.0.1:$target_port/health/liveliness" "front"      120 readiness || true
    _ferry_wait_http "http://127.0.0.1:$LOCAL_ORCH_PORT/ferry/local" "local-orch (on demand)" 30 || true
    [[ -n "${LOCAL_EXTRA_MODELS:-}" ]] && _ferry_local_wait_extras

    echo "================================================================="
    echo ">>> Stack up. Lanes served on http://$MDNS_NAME:$target_port/v1 :"
    # Catalogue content, so it needs the bearer when the front door is keyed.
    local -a banner_auth=()
    [[ -n "${LITELLM_MASTER_KEY:-}" ]] && banner_auth=(-H "Authorization: Bearer $LITELLM_MASTER_KEY")
    curl -fsS -m 5 "${banner_auth[@]}" "http://127.0.0.1:$target_port/v1/models" 2>/dev/null \
      | python3 -c "import json,sys; [print('       ' + m['id']) for m in json.load(sys.stdin).get('data', [])]" 2>/dev/null \
      || echo "       (front door not answering yet — check $cloud_log)"
    echo "-----------------------------------------------------------------"
    echo "    Onboard clients:  ferry share"
    echo "    Live dashboard:   ferry dash"
    echo "    Stop everything:  ferry down"
    echo "================================================================="

  elif [[ "$LAUNCH_MODE" == "local-orch" || "$LAUNCH_MODE" == "local" || "$LAUNCH_MODE" == "local-sub" ]]; then
    # ONE lane on the target port: the local orchestrator model, no litellm in
    # front. Clients address it by its HuggingFace id, not by a lane name.
    # local-sub is the same model since v1.55.0, so --local-sub lands here too.
    echo ">>> Launching the local lane alone (no route proxy)."
    echo "    (subagent fan-out: raise LOCAL_ORCH_MAX_SEQS to admit more concurrent agents)"
    # On demand (#8), like the stack: the model loads on the first request.
    _ferry_launch_local_ondemand "local-orch" "$target_port" "$LOCAL_ORCH_BACKEND_PORT" \
      "$LOCAL_LOG" "$LOG_DIR/local-orch-$LOCAL_ORCH_BACKEND_PORT.log" \
      "$LOCAL_MODEL_ORCH" "$LOCAL_DRAFT_ORCH" \
      "$LOCAL_ORCH_KV_BITS" "$LOCAL_ORCH_MAX_KV" "$LOCAL_ORCH_MAX_SEQS" "$LOCAL_ORCH_APC_BLOCKS" \
      "$LOCAL_DRAFT_BLOCK_ORCH" \
      "$LOCAL_ORCH_CHECKPOINT_ENTRIES" "$LOCAL_ORCH_CHECKPOINT_INTERVAL" "$LOCAL_ORCH_APC_MEMORY_GB"
    _ferry_wait_http "http://127.0.0.1:$target_port/ferry/local" "local-orch (on demand)" 30 || true

  elif [[ "$LAUNCH_MODE" == "cloud" ]]; then
    # Start cloud API proxy
    if ! command -v litellm >/dev/null 2>&1; then
      echo "Error: 'litellm' is missing. Run: ferry install"
      exit 1
    fi

    # Verify the key this MODEL needs is present — not, as it used to be,
    # whatever key Gemini needed regardless of which model was asked for.
    local cloud_key_var
    cloud_key_var="$(_ferry_cloud_key_var "$CLOUD_PROVIDER")"
    if [[ -n "$cloud_key_var" && -z "${(P)cloud_key_var:-}" ]]; then
      echo "Error: $cloud_key_var is not set in your environment or ~/.config/ferry/secrets.env."
      echo "       ($CLOUD_MODEL is a '$CLOUD_PROVIDER' model.)"
      exit 1
    fi

    _ferry_colors
    echo ">>> Proxying to Cloud Model: ${C_GREEN}$CLOUD_MODEL${C_RESET}"
    echo "    Port: $target_port"
    
    # Launch LiteLLM proxy
    _ferry_reset_log "$cloud_log"
    _ferry_export_chatgpt_instructions
    nohup litellm \
      --model "$CLOUD_MODEL" \
      --port "$target_port" \
      --host 0.0.0.0 >> "$cloud_log" 2>&1 & disown

    echo ">>> Cloud proxy running in background. Log: $cloud_log"
  elif [[ "$LAUNCH_MODE" == "route" ]]; then
    # The CLOUD half of the stack: the litellm route config without the local GPU
    # lanes. Same config file, same lane names — `local-orch`/`local-sub` are still
    # listed by /v1/models but have no backend running, so calls to them fail.
    if ! command -v litellm >/dev/null 2>&1; then
      echo "Error: 'litellm' is missing. Run: ferry install"
      exit 1
    fi

    _ferry_require_route_config
    _ferry_warn_missing_keys

    echo ">>> Serving the CLOUD lanes via litellm route config:"
    echo "    Config: $FERRY_ROUTE_CONFIG"
    echo "    Port:   $target_port"
    if (( local_off_banner )); then
      echo "    Local GPU lanes are OFF (local-orch, local-sub)."
      echo "    Opt in with:  ferry up --with-local    (or set FERRY_LOCAL=1)"
    fi

    _ferry_reset_log "$cloud_log"
    if ! _ferry_launch_front "$FERRY_ROUTE_CONFIG" "$target_port" "$cloud_log"; then
      echo "    note: catalogue filter unavailable — serving litellm directly"
      echo "          (/v1/models will advertise the fallback hops too)"
      _ferry_export_chatgpt_instructions
      nohup litellm \
        --config "$FERRY_ROUTE_CONFIG" \
        --port "$target_port" \
        --num_workers "$FERRY_FRONT_WORKERS" \
        --host 0.0.0.0 >> "$cloud_log" 2>&1 & disown
    fi

    echo ">>> Route proxy running in background. Log: $cloud_log"
    # The printed command is meant to be pasted, so it references the variable
    # (resolved by the pasting shell) rather than echoing the key itself.
    if [[ -n "${LITELLM_MASTER_KEY:-}" ]]; then
      echo "    Served lanes:  curl -s -H \"Authorization: Bearer \$LITELLM_MASTER_KEY\" http://127.0.0.1:$target_port/v1/models"
    else
      echo "    Served lanes:  curl -s http://127.0.0.1:$target_port/v1/models"
    fi
  elif [[ "$LAUNCH_MODE" == "schematron" ]]; then
    # ONE lane on its OWN door: a filtered copy of the route config carrying
    # ONLY the `schematron` deployment, so a scraper workload gets a dedicated
    # endpoint that runs alongside (or instead of) the main stack. This door
    # never touches :$PORT, and :$PORT never touches it back: a different
    # config file, a different log, and the port refusal above instead of a
    # silent reap.
    if ! command -v litellm >/dev/null 2>&1; then
      echo "Error: 'litellm' is missing. Run: ferry install"
      exit 1
    fi
    _ferry_require_route_config
    _ferry_warn_missing_keys

    # Filter with a real YAML parser, not text slicing: operators keep
    # commented-out example blocks in litellm.yaml, and a hand-rolled block
    # extractor trips on exactly those. PyYAML is not stdlib, so run the
    # extractor on the first interpreter that has it — the host python3 when
    # it does, else the litellm tool venv's own python (guaranteed there: the
    # catalogue front itself imports yaml from that interpreter).
    # Deterministic destination, regenerated on every launch, written
    # atomically so a litellm still reading the old copy never sees a
    # half-written file.
    local filt_py=""
    if python3 -c "import yaml" >/dev/null 2>&1; then
      filt_py=python3
    else
      local cand; cand="$(_ferry_front_python 2>/dev/null)" || cand=""
      if [[ -n "$cand" ]] && "$cand" -c "import yaml" >/dev/null 2>&1; then
        filt_py="$cand"
      fi
    fi
    if [[ -z "$filt_py" ]]; then
      echo "Error: no python with PyYAML to filter the route config."
      echo "       Run: ferry install"
      exit 1
    fi
    local schematron_config="$HOME/.config/ferry/litellm-schematron.yaml"
    local upstream
    upstream="$("$filt_py" - "$FERRY_ROUTE_CONFIG" "$schematron_config" schematron <<'SCHEMFILTER_EOF'
import os
import sys

import yaml

src, dst, lane = sys.argv[1], sys.argv[2], sys.argv[3]
with open(src) as fh:
    cfg = yaml.safe_load(fh) or {}

# Keep ONLY this lane's deployment(s): fallback hops of other lanes would
# 401-or-500 without their primaries, and this door's catalogue is one name.
deployments = [m for m in (cfg.get("model_list") or [])
               if isinstance(m, dict) and m.get("model_name") == lane]
if not deployments:
    sys.exit("Error: no '%s' deployment in %s — add one (see litellm-route-example.yaml)."
             % (lane, src))

out = {"model_list": deployments}

# master_key rides in general_settings; dropped and this door would be the one
# unauthenticated listener on 0.0.0.0. Kept verbatim, like everything below:
# trim to what one lane needs, but never rewrite values.
if isinstance(cfg.get("general_settings"), dict):
    out["general_settings"] = cfg["general_settings"]

# drop_params / num_retries / request_timeout / callbacks travel as a unit —
# the prometheus callback mounts /metrics on THIS app (no second port), so it
# cannot collide with the main door's own /metrics.
if isinstance(cfg.get("litellm_settings"), dict):
    out["litellm_settings"] = cfg["litellm_settings"]

router_settings = dict(cfg.get("router_settings") or {})
fallbacks = router_settings.get("fallbacks")
if isinstance(fallbacks, list):
    # Other lanes' entries name model groups this file no longer carries.
    router_settings["fallbacks"] = [e for e in fallbacks
                                    if isinstance(e, dict) and lane in e]
out["router_settings"] = router_settings

if os.path.dirname(dst):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
tmp = dst + ".tmp"
with open(tmp, "w") as fh:
    yaml.safe_dump(out, fh, sort_keys=False, default_flow_style=False)
os.replace(tmp, dst)

# The upstream model string, for the launch banner.
print(deployments[0].get("litellm_params", {}).get("model", lane))
SCHEMFILTER_EOF
)" || exit 1

    local schematron_log="$LOG_DIR/schematron-$target_port.log"
    echo ">>> Serving ONLY the schematron lane (filtered from $FERRY_ROUTE_CONFIG):"
    echo "    Config: $schematron_config"
    echo "    Port:   $target_port"

    # The `schematron` deployment is a cloud model (v1.55.0; it was a local
    # MLX lane on :8100 in v1.36.0 to v1.54.0), so this door launches no
    # backend: it fronts OpenRouter through the filtered config, nothing else.

    _ferry_reset_log "$schematron_log"
    # _ferry_launch_front is trivially reusable here: the filtered config
    # carries the lane's own `public: true`, so the catalogue filter trims
    # /v1/models to exactly this lane — no fallback hops exist to hide. One
    # worker: this door serves one extraction lane, not the multi-lane pool.
    if ! _ferry_launch_front "$schematron_config" "$target_port" "$schematron_log" 1; then
      echo "    note: catalogue filter unavailable — serving litellm directly"
      _ferry_export_chatgpt_instructions
      nohup litellm \
        --config "$schematron_config" \
        --port "$target_port" \
        --num_workers 1 \
        --host 0.0.0.0 >> "$schematron_log" 2>&1 & disown
    fi
    _ferry_wait_http "http://127.0.0.1:$target_port/health/liveliness" "schematron" 120 readiness || true

    echo "================================================================="
    echo "   FERRY SCHEMATRON — extraction lane"
    echo "================================================================="
    echo "   Endpoint:  http://$MDNS_NAME:$target_port/v1"
    echo "   Model:     schematron  (upstream: $upstream)"
    echo "   Main door :$PORT is untouched — this door is independent of it."
    echo "-----------------------------------------------------------------"
    echo "   The JSON schema goes INSIDE the user message (Schematron's prompt"
    echo "   contract) — ferry fronts the model verbatim and rewrites nothing."
    echo "   cdp-toolkit: export CDP_EXTRACT_BASE_URL=http://127.0.0.1:$target_port/v1"
    echo "   Stop this door only: ferry down --port $target_port"
    echo "   Log: $schematron_log"
    echo "================================================================="
  fi

  # The share server and the relay are separate background processes that a
  # host reboot drops; restore them so a plain `ferry up` brings the whole host
  # back. The schematron door is a companion that never touches :$PORT, so it
  # skips this. A failure only warns: it must not change `ferry up`'s status.
  if [[ "$LAUNCH_MODE" != "schematron" ]]; then
    echo ">>> Ensuring the share server and relay are up..."
    _ferry_ensure_share_relay || echo "    (share/relay not fully up; run 'ferry share' / 'ferry relay' by hand)"
  fi
  return 0
}

cmd_down() {
  if (( CLIENT_MODE )); then
    echo "Error: Command 'ferry down' is only available on the LLM-Ferry Host Mac."
    exit 1
  fi

  # `ferry down --port P` stops ONLY the ferry proxy on :P — the way to take
  # down a companion door (e.g. the schematron extractor on :$SCHEMATRON_PORT)
  # without disturbing the main endpoint or the GPU lanes.
  local stop_port=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -p|--port)
        stop_port="$2"
        shift 2
        ;;
      *)
        echo "Unknown option: $1"
        usage
        ;;
    esac
  done

  if [[ -n "$stop_port" ]]; then
    echo ">>> Stopping ONLY the ferry proxy on :$stop_port (everything else stays up)..."
    _ferry_stop_litellm "$stop_port"
    _ferry_free_port "$stop_port"

    echo ">>> Success: :$stop_port cleared."
    return 0
  fi

  echo ">>> Stopping all LLM-Ferry servers, cloud proxies, and share servers..."

  # Terminate the local lane's on-demand supervisor FIRST (#8): on SIGTERM it
  # stops its model server itself, and with it gone nothing restarts one.
  pkill -f "ferry-local-ondemand-marker" || true
  # Then any model server: one pkill covers a server the supervisor was still
  # stopping, a pre-v1.56.0 eager server, and a host-serve.sh server.
  pkill -f mlx_vlm.server || true

  # Belt-and-braces: free the stack's internal lane ports even if something OTHER
  # than mlx_vlm.server ended up holding one (a wedged uvicorn child, a stale
  # process from a killed run). Without this a later `ferry up` finds the port
  # taken and the lane silently never binds.
  # 8093 and 8100 are the RETIRED local-sub and local-schematron ports
  # (v1.55.0): still freed here so a host upgraded while a v1.54.0 stack was
  # running does not strand those servers' weights in memory.
  for _p in "$LOCAL_ORCH_PORT" 8093 8100; do
    if lsof -nP -iTCP:"$_p" -sTCP:LISTEN >/dev/null 2>&1; then
      lsof -ti tcp:"$_p" | xargs kill -9 2>/dev/null || true
    fi
  done
  # The extra local models' supervisor and backend ports (LOCAL_EXTRA_MODELS).
  for _p in $(_ferry_local_extra_ports); do
    if lsof -nP -iTCP:"$_p" -sTCP:LISTEN >/dev/null 2>&1; then
      lsof -ti tcp:"$_p" | xargs kill -9 2>/dev/null || true
    fi
  done
  
  # Terminate LiteLLM proxies. Both matchers plus the WAIT live in
  # _ferry_stop_litellm: `ferry down && ferry up` used to race, because litellm
  # keeps writing its log for a few seconds after `down` returns, and the next
  # launch would then truncate that same inode underneath it (see _ferry_reset_log).
  _ferry_stop_litellm

  # Terminate sharing Python servers. They run as `python3 - <port> <dir> ferry-share-marker`
  # with the script fed on stdin via heredoc, so "DynamicHandler" lives in stdin and never
  # appears in argv — `pkill -f DynamicHandler` could never match them and leaked a server
  # every session. We tag them with a stable sentinel arg and match that instead.
  pkill -f "ferry-share-marker" || true
  pkill -f "host-share.sh" || true

  # Terminate the experimental HuggingFace pass-through proxy (tagged with its sentinel arg).
  pkill -f "ferry-hf-marker" || true

  # Terminate the general HTTP(S) download forward proxy (tagged with its sentinel arg).
  pkill -f "ferry-proxy-marker" || true

  # Terminate the browser VNC viewer (its bridges die with it; the published
  # ports themselves belong to the relay, killed just below).
  pkill -f "ferry-vnc-marker" || true

  # Terminate the reverse-expose relay. Killing it drops every control connection,
  # which is what makes each client's published port close with it — an exposure
  # must not survive the thing that was supposed to be publishing it.
  if pkill -f "ferry-relay-marker" 2>/dev/null; then
    rm -f "$RELAY_STATE_FILE"
  fi

  echo ">>> Success: All servers stopped."
}

# cmd_reload — restart ONLY the litellm front door, leaving the local lane's
# on-demand supervisor on :$LOCAL_ORCH_PORT (and a model it has loaded) as is.
# Route-config edits (a new fallback hop, a retuned chain, a new key) only need
# the proxy to re-read ~/.config/ferry/litellm.yaml; a full `ferry down && ferry
# up` would also drop a loaded model. This is the fast path for config changes.
cmd_reload() {
  if (( CLIENT_MODE )); then
    echo "Error: Command 'ferry reload' is only available on the LLM-Ferry Host Mac."
    exit 1
  fi
  if ! command -v litellm >/dev/null 2>&1; then
    echo "Error: 'litellm' is missing. Run: ferry install"
    exit 1
  fi
  _ferry_require_route_config
  _ferry_warn_missing_keys

  local target_port="$PORT" cloud_log="$CLOUD_LOG"
  echo ">>> Reloading the front door (config re-read; GPU lanes stay warm)..."
  _ferry_stop_litellm "$target_port"
  _ferry_free_port "$target_port"

  echo ">>> [front] litellm --config $FERRY_ROUTE_CONFIG"
  echo "        port   :$target_port"
  echo "        workers:$FERRY_FRONT_WORKERS"
  echo "        log    $cloud_log"
  if ! _ferry_launch_front "$FERRY_ROUTE_CONFIG" "$target_port" "$cloud_log"; then
    echo "        note: catalogue filter unavailable — serving litellm directly"
    _ferry_export_chatgpt_instructions
    nohup litellm \
      --config "$FERRY_ROUTE_CONFIG" \
      --port "$target_port" \
      --num_workers "$FERRY_FRONT_WORKERS" \
      --host 0.0.0.0 >> "$cloud_log" 2>&1 & disown
  fi

  _ferry_wait_http "http://127.0.0.1:$target_port/health/liveliness" "front" 120 readiness || true

  local -a banner_auth=()
  [[ -n "${LITELLM_MASTER_KEY:-}" ]] && banner_auth=(-H "Authorization: Bearer $LITELLM_MASTER_KEY")
  echo "================================================================="
  echo ">>> Front door reloaded on http://$MDNS_NAME:$target_port/v1 :"
  curl -fsS -m 5 "${banner_auth[@]}" "http://127.0.0.1:$target_port/v1/models" 2>/dev/null \
    | python3 -c "import json,sys; [print('       ' + m['id']) for m in json.load(sys.stdin).get('data', [])]" 2>/dev/null \
    || echo "       (not answering yet — check $cloud_log)"
  echo "    GPU lanes untouched. Full stack restart: ferry down && ferry up"
  echo "================================================================="
}

# cmd_reload_local: restart ONLY the local lane's on-demand supervisor (and
# with it the mlx_vlm.server it guards), so a changed LOCAL_ORCH_* setting
# (window, snapshot slots, ...) takes effect without touching the front door or
# any cloud lane. It waits (bounded by FERRY_RELOAD_LOCAL_WAIT, default 300 s)
# until the supervisor reports nothing in flight, so no request is cut off, and
# it refuses when $LOCAL_ORCH_PORT is held by anything but ferry's supervisor.
cmd_reload_local() {
  if (( CLIENT_MODE )); then
    echo "Error: Command 'ferry reload-local' is only available on the LLM-Ferry Host Mac."
    exit 1
  fi
  local port="$LOCAL_ORCH_PORT" holder="" rc=0 waited=0 bound="${FERRY_RELOAD_LOCAL_WAIT:-300}" st="" pid=""
  # Extra local models: check the whole list before anything is stopped.
  if [[ -n "${LOCAL_EXTRA_MODELS:-}" ]]; then
    _ferry_local_models_check || exit 1
  fi
  holder=$(_ferry_port_holder "$port" ferry-local-ondemand-marker) || rc=$?
  if (( rc == 1 )); then
    echo "Error: the local lane is not running on :$port. Start it with: ferry up --with-local"
    exit 1
  elif (( rc == 2 )); then
    echo "Error: :$port is held by something other than ferry's local supervisor ($holder); nothing touched."
    exit 1
  fi
  echo ">>> Waiting (at most ${bound}s) until the local lane has nothing in flight..."
  while :; do
    st=$(curl -fsS -m 5 "http://127.0.0.1:$port/ferry/local" 2>/dev/null) || st=""
    [[ "$st" == *'"inflight": 0'* ]] && break
    if (( waited >= bound )); then
      echo "Error: the local lane stayed busy for ${bound}s; nothing touched. Try again later."
      exit 1
    fi
    sleep 5
    waited=$(( waited + 5 ))
  done
  pid=$(lsof -t -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | head -1)
  echo ">>> Stopping the local supervisor (pid $pid); its server stops with it."
  kill -TERM "$pid" 2>/dev/null || true
  waited=0
  while kill -0 "$pid" 2>/dev/null && (( waited < 30 )); do
    sleep 1
    waited=$(( waited + 1 ))
  done
  if kill -0 "$pid" 2>/dev/null; then
    echo "Error: the local supervisor (pid $pid) did not stop within 30s."
    exit 1
  fi
  if [[ -n "${LOCAL_EXTRA_MODELS:-}" ]]; then
    # local-orch comes back under the memory guard, then each extra model's
    # supervisor is restarted the same careful way.
    _ferry_local_start_orch_guarded || exit 1
  else
    _ferry_launch_local_ondemand "local-orch" "$port" "$LOCAL_ORCH_BACKEND_PORT" \
      "$LOCAL_ONDEMAND_LOG" "$LOCAL_ORCH_LOG" \
      "$LOCAL_MODEL_ORCH" "$LOCAL_DRAFT_ORCH" \
      "$LOCAL_ORCH_KV_BITS" "$LOCAL_ORCH_MAX_KV" "$LOCAL_ORCH_MAX_SEQS" "$LOCAL_ORCH_APC_BLOCKS" \
      "$LOCAL_DRAFT_BLOCK_ORCH" \
      "$LOCAL_ORCH_CHECKPOINT_ENTRIES" "$LOCAL_ORCH_CHECKPOINT_INTERVAL" "$LOCAL_ORCH_APC_MEMORY_GB"
  fi
  _ferry_wait_http "http://127.0.0.1:$port/ferry/local" "local-orch (on demand)" 30 || true
  if [[ -n "${LOCAL_EXTRA_MODELS:-}" ]]; then
    _ferry_local_reload_extras || exit 1
  fi
  echo ">>> Local lane reloaded; the model loads on the next request. Front door untouched."
}

# _ferry_port_holder <port> <marker>
# Is the thing listening on <port> ferry's own? Each ferry service carries a kill
# sentinel (ferry-relay-marker, ...) in its argv, so the argv tells ferry's
# process from a stranger that merely holds the port.
#   rc 1: nothing listens          rc 0: a listener's argv contains <marker>
#   rc 2: held by something else   (prints "PID <pid>: <args>" of the first holder)
_ferry_port_holder() {
  local port="$1" marker="$2" pid args first=""
  local -a pids
  pids=( ${(f)"$(lsof -t -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null)"} )
  (( ${#pids} )) || return 1
  for pid in $pids; do
    args=$(ps -p "$pid" -o args= 2>/dev/null)
    [[ "$args" == *"$marker"* ]] && return 0
    [[ -z "$first" ]] && first="PID $pid: ${args[1,120]}"
  done
  echo "$first"
  return 2
}

cmd_status() {
  local adv_override=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --advertise)
        if [[ $# -lt 2 ]]; then echo "Error: --advertise needs auto, lan, zerotier or an IPv4"; exit 1; fi
        adv_override="$2"; shift 2 ;;
      -h|--help)
        echo "Usage: ferry status [--advertise auto|lan|zerotier|IPv4]"
        echo "  --advertise X  which address the Blink/iOS ssh lines use, for this run only"
        echo "                 (the saved choice is 'ferry advertise'; now: $(_ferry_advertise_choice))"
        return 0 ;;
      *) echo "Unknown option for 'ferry status': $1"; exit 1 ;;
    esac
  done
  _ferry_colors
  if (( CLIENT_MODE )); then
    echo "================================================================="
    echo "                 LLM-FERRY CLIENT DIAGNOSTICS"
    echo "================================================================="
    echo "Config Profile:      $CLIENT_CONF"
    echo "Host Target Server:  http://$CLIENT_HOST:$CLIENT_PORT"
    echo "Host Telemetry Port: http://$CLIENT_HOST:$CLIENT_SHARE_PORT"
    echo "================================================================="
    
    echo ">>> Probing network connectivity to Host Mac..."
    # Connectivity is readiness, not catalogue content: under master_key
    # (v1.22.0) the catalogue answers 401 to a keyless probe, and that still
    # proves the host is reachable and serving, so count it ONLINE. Kept on
    # /v1/models rather than /health/liveliness because the target may be a
    # bare MLX lane (ferry up --local), which serves no liveliness route.
    local probe_code="$(curl -sS -m 3 -o /dev/null -w '%{http_code}' "http://$CLIENT_HOST:$CLIENT_PORT/v1/models" 2>/dev/null || true)"
    if [[ "$probe_code" == 2* ]] || [[ "$probe_code" == "401" ]]; then
      echo ">>> Connection Health: ${C_GREEN}ONLINE${C_RESET}"
      [[ "$probe_code" == "401" ]] && echo "    (front door is behind master_key auth — export LITELLM_MASTER_KEY to read the lane list)"

      # Query active model. Catalogue content: send the bearer when this box
      # has the host's key; without one this degrades to skipping the line.
      local -a status_auth=()
      [[ -n "${LITELLM_MASTER_KEY:-}" ]] && status_auth=(-H "Authorization: Bearer $LITELLM_MASTER_KEY")
      local models=$(curl -fsS -m 2 "${status_auth[@]}" "http://$CLIENT_HOST:$CLIENT_PORT/v1/models" 2>/dev/null || echo "")
      if [[ -n "$models" ]]; then
        local active=$(echo "$models" | python3 -c "import json,sys; d=json.load(sys.stdin).get('data',[]); print(d[0]['id'] if d else 'None')")
        echo "    Currently active model on Host: ${C_GREEN}$active${C_RESET}"
      fi
    else
      echo ">>> Connection Health: ${C_RED}OFFLINE${C_RESET} (Check Wi-Fi/cable or network status)"
    fi
    # Issue #14: the localhost forwarder, and whether macOS Local Network
    # privacy is what stands between this machine's tools and the host.
    # macOS only; the diagnosis only when the host answered (OFFLINE already
    # says the rest, and the probe would just wait out its timeout).
    if (( $+functions[_ferry_forwarder_status_lines] )) && [[ "$(uname -s)" == Darwin ]]; then
      echo "================================================================="
      _ferry_forwarder_status_lines
      if [[ "$probe_code" == 2* || "$probe_code" == 401 ]]; then
        _ferry_forwarder_status_diagnosis
      fi
    fi
    echo "================================================================="
    return
  fi

  # Host status
  echo "================================================================="
  echo "                 LLM-FERRY SYSTEM ACTIVE LISTENERS"
  echo "================================================================="
  echo "Host mDNS Domain:    http://$MDNS_NAME"
  echo "Host active LAN IP:  http://$LAN_IP"
  local _adv_hdr _adv_hdr_rc=0
  _adv_hdr="$(advertise_ip "$adv_override")" || _adv_hdr_rc=$?
  if (( _adv_hdr_rc == 0 )); then
    echo "Phone address:       $_adv_hdr  ($(_ferry_advertise_choice "$adv_override"); 'ferry advertise' changes it)"
  else
    echo "Phone address:       ${C_YELLOW}unresolved${C_RESET} ($(_ferry_advertise_choice "$adv_override"): $_adv_hdr)"
  fi
  echo "================================================================="

  # Check active ports. $PORT is the client-facing door; the MLX lane ports are
  # INTERNAL backends (only populated in stack mode) and are labelled as such so
  # an OFFLINE lane port is not mistaken for the endpoint being down.
  local _label
  for p in "$PORT" "$LOCAL_ORCH_PORT" "$SHARE_PORT"; do
    case "$p" in
      "$PORT")            _label="endpoint" ;;
      "$LOCAL_ORCH_PORT") _label="local-orch + local-sub lane (internal)" ;;
      "$SHARE_PORT")      _label="client share" ;;
      *)                  _label="" ;;
    esac
    if lsof -nP -iTCP:"$p" -sTCP:LISTEN >/dev/null 2>&1; then
      local pid=$(lsof -t -iTCP:"$p" -sTCP:LISTEN | head -1)
      local cmd=$(ps -p "$pid" -o comm= 2>/dev/null | xargs basename 2>/dev/null || echo "unknown")
      echo ">>> Port $p ($_label) is ${C_GREEN}ONLINE${C_RESET} (PID: $pid, Command: $cmd)"
      if [[ "$p" == "$PORT" ]]; then
        # The domestic-fleet guard and the client lock live in ferry's front
        # door (front/ferry_front.py). A bare litellm on this port has neither.
        local _fd_rc=0 _fd_holder
        _fd_holder=$(_ferry_port_holder "$p" ferry_front.py) || _fd_rc=$?
        if (( _fd_rc == 2 )); then
          echo "    ${C_RED}WARNING: :$p is served by ${_fd_holder#PID *: }, not ferry's front door — the domestic-fleet guard and client lock are NOT active. Run: ferry reload${C_RESET}"
        fi
      fi

      # On demand since v1.56.0 (#8): the port holder is the supervisor, and the
      # model server (if loaded) is its backend. /ferry/local says which, and
      # never loads the model. A pre-v1.56.0 eager server has no such route and
      # falls through to the argv read below.
      local _od="" _od_pid=""
      if [[ "$p" == "$LOCAL_ORCH_PORT" ]]; then
        _od=$(curl -fsS -m 3 "http://127.0.0.1:$p/ferry/local" 2>/dev/null \
          | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["state"], d.get("backend_pid") or "", d.get("idle_secs"), d.get("inflight"))' 2>/dev/null) || _od=""
        if [[ -n "$_od" ]]; then
          local -a _odf=(${=_od})
          if [[ "${_odf[1]}" == "ready" && -n "${_odf[2]}" && "${_odf[2]}" == <-> ]]; then
            _od_pid="${_odf[2]}"
            echo "    On demand: model ${C_GREEN}LOADED${C_RESET} (server PID $_od_pid, ${_odf[4]} in flight; unloads after ${_odf[3]}s idle)"
          else
            echo "    On demand: model ${C_YELLOW}not loaded${C_RESET} (${_odf[1]}; the next local-orch/local-sub request loads it)"
          fi
        fi
      fi

      # phys_footprint is the number that matters for an MLX lane — RSS is blind
      # to wired GPU memory, so `ps` cheerfully under-reports a 50GB model server.
      local _fp_pid="$pid"
      [[ -n "$_od" ]] && _fp_pid="$_od_pid"
      if [[ "$p" == "$LOCAL_ORCH_PORT" && -n "$_fp_pid" ]] && command -v footprint >/dev/null 2>&1; then
        local fp=$(footprint "$_fp_pid" 2>/dev/null | grep -iE "phys_footprint" | head -1 | tr -s ' ')
        [[ -n "$fp" ]] && echo "    Memory: $fp"
      fi

      if [[ "$p" == "$LOCAL_ORCH_PORT" ]]; then
        # An MLX lane's /v1/models lists the whole HuggingFace CACHE, not what is
        # loaded — printing it would advertise eight models this lane cannot serve
        # without a reload. The launch line is the truth, so read --model from argv.
        local loaded=""
        [[ -z "$_od" || -n "$_od_pid" ]] && loaded=$(ps -p "${_od_pid:-$pid}" -o args= 2>/dev/null | sed -E 's/.*--model[= ]+([^ ]+).*/\1/')
        [[ -n "$loaded" ]] && echo "    Model loaded: ${C_GREEN}$loaded${C_RESET}"
        echo "    (internal backend — address this lane as a lane name on :$PORT, not here)"
      elif [[ "$p" != "$SHARE_PORT" ]]; then
        # The front door: list every lane it serves, not just the first one.
        # Catalogue content, so under master_key (v1.22.0) the bearer is needed;
        # without a key this degrades to no listing, exactly as before.
        local -a models_auth=()
        [[ -n "${LITELLM_MASTER_KEY:-}" ]] && models_auth=(-H "Authorization: Bearer $LITELLM_MASTER_KEY")
        local models=$(curl -fsS -m 3 "${models_auth[@]}" "http://127.0.0.1:$p/v1/models" 2>/dev/null || echo "")
        if [[ -n "$models" ]]; then
          local served=$(echo "$models" | python3 -c "import json,sys; print(' '.join(m['id'] for m in json.load(sys.stdin).get('data',[])))" 2>/dev/null || echo "")
          if [[ -n "$served" ]]; then
            echo "    Lanes served: ${C_GREEN}$served${C_RESET}"
            local first=${served%% *}
            # max_tokens 256, not 10. Every lane on this endpoint is now a
            # REASONING model, and reasoning tokens are drawn from the same
            # budget as the answer: at 10 the whole allowance is spent thinking
            # and the response comes back finish_reason=length with
            # content=null. The one command status hands you to prove the stack
            # is alive then reads as a dead lane. Measured on the orch lane
            # 2026-08-26: reasoning_tokens 7, text_tokens 3, content None.
            # Under master_key the pasted command would 401, so the auth hint
            # references the VARIABLE — the pasting shell resolves it, and the
            # key value itself is never printed.
            local auth_hint=""
            [[ -n "${LITELLM_MASTER_KEY:-}" ]] && auth_hint=" -H \"Authorization: Bearer \$LITELLM_MASTER_KEY\""
            echo "    Test with: curl -fsS${auth_hint} -H \"Content-Type: application/json\" -d '{\"model\":\"$first\",\"messages\":[{\"role\":\"user\",\"content\":\"Say Hello!\"}],\"max_tokens\":256}' http://$MDNS_NAME:$p/v1/chat/completions"
          fi
        fi
      fi
    else
      echo ">>> Port $p ($_label) is ${C_RED}OFFLINE${C_RESET}"
    fi
  done

  # Experimental HuggingFace pass-through proxy (only reported when running).
  local _holder _rc
  _rc=0; _holder=$(_ferry_port_holder "$HF_PORT" ferry-hf-marker) || _rc=$?
  if (( _rc == 0 )); then
    local hf_pid=$(lsof -t -nP -iTCP:"$HF_PORT" -sTCP:LISTEN | head -1)
    echo ">>> Port $HF_PORT is ${C_GREEN}ONLINE${C_RESET} (HF pass-through proxy, PID: $hf_pid)"
  elif (( _rc == 2 )); then
    echo ">>> Port $HF_PORT (HF pass-through proxy) is ${C_YELLOW}held by another process, not ferry's${C_RESET}: $_holder"
    echo "    'ferry serve-hf' cannot start until it is freed."
  fi

  # General HTTP(S) download forward proxy (only reported when running).
  _rc=0; _holder=$(_ferry_port_holder "$PROXY_PORT" ferry-proxy-marker) || _rc=$?
  if (( _rc == 0 )); then
    echo ">>> HTTP download proxy is ${C_GREEN}ONLINE${C_RESET} (port $PROXY_PORT)"
  elif (( _rc == 2 )); then
    echo ">>> Port $PROXY_PORT (HTTP download proxy) is ${C_YELLOW}held by another process, not ferry's${C_RESET}: $_holder"
    echo "    'ferry serve-proxy' cannot start until it is freed."
  fi

  # Reverse-expose relay, and — the part that matters — every port a client has
  # published through it. A port opened on this machine on someone else's behalf
  # must be visible here, or nobody can answer "what is this host serving?".
  _rc=0; _holder=$(_ferry_port_holder "$RELAY_PORT" ferry-relay-marker) || _rc=$?
  local _relay_rc=$_rc
  if (( _rc == 1 )); then
    echo ">>> Port $RELAY_PORT (reverse relay) is ${C_RED}OFFLINE${C_RESET}"
  elif (( _rc == 2 )); then
    echo ">>> Port $RELAY_PORT (reverse relay) is ${C_YELLOW}held by another process, not ferry's${C_RESET}: $_holder"
    echo "    'ferry relay' cannot start until it is freed."
  elif (( _rc == 0 )); then
    echo ">>> Reverse relay is ${C_GREEN}ONLINE${C_RESET} (control port $RELAY_PORT)"
    if [[ -f "$RELAY_STATE_FILE" ]]; then
      python3 - "$RELAY_STATE_FILE" <<'PYEOF' || true
import json, sys
try:
    pub = json.load(open(sys.argv[1]))
    if not isinstance(pub, dict):
        pub = {}
    pub = {p: i for p, i in pub.items() if str(p).isascii() and str(p).isdigit() and isinstance(i, dict)}
    if not pub:
        print("    No ports published right now.")
    for port, info in sorted(pub.items(), key=lambda kv: int(kv[0])):
        label = f" ({info['label']})" if info.get("label") else ""
        kind = info.get("kind", "tcp")
        binds = info.get("binds") if isinstance(info.get("binds"), list) else [info.get("bind", "?")]
        print(f"    Published {','.join(str(b) for b in binds)}:{port} [{kind}] for {info.get('client', '?')}{label}"
              f"  since {info.get('since', '?')}")
except Exception:
    sys.exit(0)
PYEOF
    fi
  fi

  # Browser VNC viewer: one URL per screen a client has published with expose-vnc.
  _rc=0; _holder=$(_ferry_port_holder "$VNC_PORT" ferry-vnc-marker) || _rc=$?
  if (( _rc == 2 )); then
    echo ">>> Port $VNC_PORT (VNC viewer) is ${C_YELLOW}held by another process, not ferry's${C_RESET}: $_holder"
    echo "    'ferry serve-vnc' cannot start until it is freed."
  elif (( _rc == 0 )); then
    echo ">>> VNC viewer is ${C_GREEN}ONLINE${C_RESET} (http://$MDNS_NAME:$VNC_PORT)"
    if [[ -f "$RELAY_STATE_FILE" ]]; then
      python3 - "$RELAY_STATE_FILE" "$MDNS_NAME" "$VNC_PORT" <<'PYEOF' || true
import json, sys
try:
    pub = json.load(open(sys.argv[1]))
    if not isinstance(pub, dict):
        pub = {}
    screens = {p: i for p, i in pub.items()
               if str(p).isascii() and str(p).isdigit() and isinstance(i, dict) and i.get("kind") == "vnc"}
    if not screens:
        print("    No screens published right now (client: ferry expose-vnc).")
    for port, info in sorted(screens.items(), key=lambda kv: int(kv[0])):
        print(f"    Screen {info.get('label') or info.get('client', '?')}: http://{sys.argv[2]}:{sys.argv[3]}/vnc/{port}")
except Exception:
    sys.exit(0)
PYEOF
    fi
  fi

  # tmux-over-ssh: one hint per client that published its sshd with expose-tmux.
  # Listed only while the relay is up: after a reboot the state file outlives
  # the relay, and its entries would read as live clients.
  if (( _relay_rc != 0 )) && [[ -f "$RELAY_STATE_FILE" ]]; then
    if grep -q '"tmux"' "$RELAY_STATE_FILE" 2>/dev/null; then
      echo "    tmux client list skipped: $RELAY_STATE_FILE is stale (relay is down, start it with: ferry relay)"
    fi
  elif [[ -f "$RELAY_STATE_FILE" ]]; then
    # The Blink/iOS line dials an IP (a .local name does not resolve over ZeroTier
    # on iOS), the one `ferry advertise` chose. rc 1 = it could not be resolved.
    local _adv_choice _adv_ip _adv_rc=0
    _adv_choice="$(_ferry_advertise_choice "$adv_override")"
    _adv_ip="$(_ferry_resolve_addr "$_adv_choice")" || _adv_rc=$?
    python3 - "$RELAY_STATE_FILE" "$_adv_choice" "$_adv_ip" "$_adv_rc" <<'PYEOF' || true
import json, re, shlex, sys
choice, adv_ip, adv_rc = sys.argv[2], sys.argv[3], sys.argv[4]
try:
    pub = json.load(open(sys.argv[1]))
    if not isinstance(pub, dict):
        pub = {}
    seats = {p: i for p, i in pub.items()
             if str(p).isascii() and str(p).isdigit() and isinstance(i, dict) and i.get("kind") == "tmux"}
    if seats:
        print(">>> tmux clients (ssh through the relay):")
        if adv_rc != "0":
            print(f"    (no phone line: advertise '{choice}' does not resolve: {adv_ip}; see 'ferry advertise')")
    for port, info in sorted(seats.items(), key=lambda kv: int(kv[0])):
        who = info.get("label") or port
        print(f"    ferry tmux {who}    (port {port}, {info.get('client', '?')})")
        if adv_rc != "0":
            continue
        binds = info.get("binds") if isinstance(info.get("binds"), list) else [info.get("bind") or "0.0.0.0"]
        user = info.get("user") or ""
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,64}", user) or user.startswith("-"):
            user = "<user>"
        if "0.0.0.0" in binds or adv_ip in binds:
            print(f"      Blink/iOS ({choice}):  ssh -p {port} {user}@{adv_ip}")
        else:
            print(f"      Blink/iOS: none; the relay binds {','.join(map(str, binds))}, not {adv_ip} ({choice})."
                  f" Add it: ferry relay --bind ...")
except Exception:
    sys.exit(0)
PYEOF
  fi

  # Offered files manifest (from `ferry offer`).
  local offered_file="$HOME/.config/ferry/offered.json"
  if [[ -f "$offered_file" ]]; then
    local offered_count=$(python3 -c "import json; print(len(json.load(open('$offered_file'))))" 2>/dev/null || echo "?")
    echo ">>> Offered files: $offered_count  ($offered_file)"
  fi
  # GitHub Copilot provider sign-in; silent unless this host uses it.
  (( $+functions[_ferry_copilot_status_line] )) && _ferry_copilot_status_line "${FERRY_ROUTE_CONFIG:-$DEFAULT_ROUTE_CONFIG}"
  echo "================================================================="
}

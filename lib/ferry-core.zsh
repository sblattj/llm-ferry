# ferry — Unified LAN AI Relay and Proxy Manager (macOS + Linux).
# Consolidates local GPU model execution (macOS / Apple Silicon only), cloud API
# proxies, and LAN sharing. On Linux the cloud/route/client/dash/share/transfer
# features all work; local GPU serving is macOS-only (use --route/--cloud/--model).
# Supports both Host Mode and Client Mode (on connecting laptops).
#
# Usage:
#   ferry install [--with-local] # Provision dependencies and global link (+ local models on opt-in)
#   ferry up [options]           # [Host] Start the cloud lanes (local GPU lanes only on --with-local / FERRY_LOCAL=1)
#   ferry down                   # [Host] Stop all relay servers, proxies, and shares
#   ferry status                 # [Dual] View active status, LAN IPs, and test connections
#   ferry share                  # [Host] Expose client-bootstrap.sh over LAN
#   ferry msg <text>             # [Client] Send a direct text message to host's ~/.config/ferry/client_logs.txt
#   ferry log                    # [Client] Pipe stdin log stream directly back to host
#   ferry offer <path>...        # [Host] Offer files/dirs for clients to fetch over the LAN
#   ferry pull <model-id>        # [Client] Pull a model from the host cache (http|hf|nc transports)
#   ferry get <name>             # [Client] Fetch an offered file/dir from the host
#   ferry send <path> <client>   # [Host] Push a file/dir to a listening client via netcat
#   ferry receive                # [Client] Listen for and receive a netcat tar stream
#   ferry serve-hf               # [Host] Start an EXPERIMENTAL HuggingFace pass-through proxy
#   ferry serve-proxy            # [Host] Start a general HTTP(S) forward proxy for client downloads
#   ferry env                    # [Client] Emit shell exports so this laptop downloads via the host proxy
#   ferry opencode               # [Client] Auto-wire opencode to route through the host (detects served models)

set -eu

APP_DIR="$(dirname "${0:A}")"
# The script's own resolved path, captured HERE at load time: inside a function
# `$0` is the function's name, so a command that needs to re-invoke ferry (the
# relay backgrounding itself) cannot compute this for itself.
FERRY_BIN_PATH="${0:A}"

# ---- Colour: for a human at a terminal, never for a pipe ----
# _ferry_colors [fd] — set C_GREEN / C_YELLOW / C_RED / C_RESET for the stream
# about to be written (fd 1 by default; pass 2 for a message going to stderr).
# When that fd is not a terminal, everything we print may be scraped by a
# script or pasted into another shell, and a value wrapped in escape codes (a
# relay token, a drop passphrase, a `curl … | zsh` bootstrap line) comes back
# subtly wrong rather than obviously broken — so the variables are empty.
# Honours https://no-color.org: a non-empty NO_COLOR disables colour even on a
# tty. Call it in the SAME redirection scope as the echo that uses the
# variables: `[[ -t 1 ]]` tests fd 1 as the caller currently sees it, so a
# function invoked as `f >log` correctly gets no colour.
# This is the ONLY place in lib/ that may contain a literal escape sequence.
C_GREEN="" C_YELLOW="" C_RED="" C_RESET=""
_ferry_colors() {
  local fd="${1:-1}"
  if [[ -t $fd && -z "${NO_COLOR:-}" ]]; then
    C_GREEN=$'\033[1;32m' C_YELLOW=$'\033[1;33m' C_RED=$'\033[1;31m' C_RESET=$'\033[0m'
  else
    C_GREEN="" C_YELLOW="" C_RED="" C_RESET=""
  fi
}

# ---- OS detection & portable host helpers (macOS + Linux) ----
case "$(uname -s)" in
  Darwin) IS_MAC=1 ;;
  *)      IS_MAC=0 ;;
esac

# detect_lan_ip — echo one primary, non-loopback IPv4 address for this host.
#   macOS: parse ifconfig directly (bypasses macOS ipconfig getifaddr quirks),
#          preferring RFC 1918 private subnets, then any non-Tailscale IP, then
#          the first address found.
#   Linux: ifconfig is often absent on Ubuntu — use iproute2 (`ip`), then
#          `hostname -I`, then ifconfig as a last resort.
detect_lan_ip() {
  if (( IS_MAC )); then
    # Parse all active non-loopback IPv4 addresses directly from ifconfig.
    local ip_list=($(ifconfig 2>/dev/null | grep "inet " | grep -v "127.0.0.1" | awk '{print $2}'))
    if [[ ${#ip_list[@]} -gt 0 ]]; then
      # 1. Prefer standard RFC 1918 private subnets (192.168.x.x, 10.x.x.x, 172.16-31.x)
      for ip in "${ip_list[@]}"; do
        if [[ "$ip" == 192.168.* || "$ip" == 10.* || "$ip" == 172.1[6-9].* || "$ip" == 172.2[0-9].* || "$ip" == 172.3[0-1].* ]]; then
          echo "$ip"
          return
        fi
      done
      # 2. Next, prefer any IP that isn't Tailscale (starts with 100.)
      for ip in "${ip_list[@]}"; do
        if [[ "$ip" != 100.* ]]; then
          echo "$ip"
          return
        fi
      done
      # 3. Fall back to first IP found (which could be Tailscale)
      echo "${ip_list[1]}"
      return
    fi
    echo "Unknown-IP"
  else
    # Linux: iproute2 first, then hostname -I, then ifconfig.
    local ip
    ip=$(ip -4 -o addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -1)
    [[ -z "$ip" ]] && ip=$(hostname -I 2>/dev/null | awk '{print $1}')
    [[ -z "$ip" ]] && ip=$(ifconfig 2>/dev/null | grep "inet " | grep -v "127.0.0.1" | awk '{print $2}' | head -1)
    [[ -n "$ip" ]] && echo "$ip" || echo "Unknown-IP"
  fi
}

# _ferry_ipv4_by_iface — one "<interface> <ipv4>" line per non-loopback address, in
# the order the OS lists them. FERRY_IFADDRS_FILE (tests) replaces the live read.
_ferry_ipv4_by_iface() {
  if [[ -n "${FERRY_IFADDRS_FILE:-}" ]]; then
    cat "$FERRY_IFADDRS_FILE"
    return 0
  fi
  if (( IS_MAC )); then
    ifconfig 2>/dev/null | awk '/^[^ \t]/ { sub(":.*", "", $1); ifc = $1 }
      $1 == "inet" && $2 != "127.0.0.1" { print ifc, $2 }'
  else
    ip -4 -o addr show 2>/dev/null | awk '$4 !~ /^127\./ { sub("/.*", "", $4); print $2, $4 }'
  fi
}

# _ferry_is_zt_iface <name> — is this interface ZeroTier's? ZeroTier names its taps
# zt* (Linux, older macOS) or feth<N> (macOS 1.6+, a fake-ethernet pair). Set
# FERRY_ZT_IFACE to an exact name when something else on the machine uses feth.
_ferry_is_zt_iface() {
  local name="$1"
  if [[ -n "${FERRY_ZT_IFACE:-}" ]]; then
    [[ "$name" == "$FERRY_ZT_IFACE" ]]
    return
  fi
  [[ "$name" == zt* || "$name" == feth<-> ]]
}

_ferry_is_rfc1918() {
  [[ "$1" == 192.168.* || "$1" == 10.* || "$1" == 172.1[6-9].* || "$1" == 172.2[0-9].* || "$1" == 172.3[0-1].* ]]
}

_ferry_is_ipv4() {
  python3 -c 'import ipaddress, sys; ipaddress.IPv4Address(sys.argv[1])' "$1" 2>/dev/null
}

# detect_zerotier_ip — the first IPv4 on a ZeroTier interface; rc 1 when there is none.
detect_zerotier_ip() {
  local ifc ip
  while read -r ifc ip; do
    [[ -n "$ip" ]] || continue
    if _ferry_is_zt_iface "$ifc"; then
      echo "$ip"
      return 0
    fi
  done < <(_ferry_ipv4_by_iface)
  return 1
}

# detect_lan_only_ip — the first private (RFC 1918) IPv4 that is a real LAN: not on
# ZeroTier, a VM bridge (bridge*, vmnet*) or a VPN tunnel (utun*). rc 1 when none.
detect_lan_only_ip() {
  local ifc ip
  while read -r ifc ip; do
    [[ -n "$ip" ]] || continue
    _ferry_is_zt_iface "$ifc" && continue
    [[ "$ifc" == bridge* || "$ifc" == vmnet* || "$ifc" == utun* ]] && continue
    if _ferry_is_rfc1918 "$ip"; then
      echo "$ip"
      return 0
    fi
  done < <(_ferry_ipv4_by_iface)
  return 1
}

# The address ferry tells a phone or tablet to dial (the Blink line in `ferry status`).
# auto (default) = detect_lan_ip, unchanged; lan / zerotier pick that network on
# purpose; anything else must be a literal IPv4. Set with `ferry advertise`, or
# per run with FERRY_ADVERTISE or `ferry status --advertise`.
ADVERTISE_FILE="$HOME/.config/ferry/advertise"

# _ferry_advertise_choice [override] — print the active choice word or IP.
_ferry_advertise_choice() {
  local c="${1:-${FERRY_ADVERTISE:-}}"
  if [[ -z "$c" && -f "$ADVERTISE_FILE" ]]; then
    c="$(head -n 1 "$ADVERTISE_FILE" 2>/dev/null | tr -d '[:space:]')"
  fi
  echo "${c:-auto}"
}

# _ferry_resolve_addr <auto|lan|zerotier|IPv4> — print the IPv4 it means right now.
# rc 1 with the reason on stdout when it cannot be resolved. Never falls back from
# zerotier to the LAN: a phone off the LAN cannot use a LAN address.
_ferry_resolve_addr() {
  local c="$1" ip=""
  case "$c" in
    auto|"")
      ip="$(detect_lan_ip)"
      [[ -n "$ip" && "$ip" != "Unknown-IP" ]] || { echo "no IPv4 address found"; return 1; } ;;
    lan)
      ip="$(detect_lan_only_ip)" || { echo "no LAN address (a private IPv4 that is not ZeroTier, a VM bridge or a tunnel)"; return 1; } ;;
    zerotier|zt)
      ip="$(detect_zerotier_ip)" || { echo "no ZeroTier address (no zt* or feth<N> interface with an IPv4; is ZeroTier joined? FERRY_ZT_IFACE names a custom one)"; return 1; } ;;
    0.0.0.0)
      ip="0.0.0.0" ;;
    *)
      if _ferry_is_ipv4 "$c"; then
        ip="$c"
      else
        echo "'$c' is not auto, lan, zerotier or an IPv4 address"
        return 1
      fi ;;
  esac
  echo "$ip"
}

# advertise_ip [override] — the address to hand a phone, per _ferry_advertise_choice.
advertise_ip() {
  _ferry_resolve_addr "$(_ferry_advertise_choice "${1:-}")"
}

# detect_mdns_name — this host's advertised .local name, lowercased.
#   macOS: scutil --get LocalHostName + ".local".
#   Linux: <hostname -s> + ".local" (avahi advertises <hostname>.local).
#   Falls back to "localhost.local" if the short name can't be resolved.
detect_mdns_name() {
  local base=""
  if (( IS_MAC )); then
    base="$(scutil --get LocalHostName 2>/dev/null | tr 'A-Z' 'a-z')"
  else
    base="$(hostname -s 2>/dev/null | tr 'A-Z' 'a-z')"
  fi
  [[ -z "$base" ]] && base="localhost"
  echo "${base}.local"
}

# ---- Ports ----
# In STACK mode (`ferry up --with-local` / FERRY_LOCAL=1) PORT is the ONE door clients use: litellm sits
# there and fans out to the cloud lanes plus the MLX backends below, which
# listen on their own ports and are NOT meant to be addressed directly by clients.
PORT="8090"               # litellm front door — the single LAN endpoint
SHARE_PORT="${FERRY_SHARE_PORT:-8095}"
HF_PORT="8096"
PROXY_PORT="8097"
RELAY_PORT="${FERRY_RELAY_PORT:-8098}"         # reverse-expose control port — clients dial IN to publish OUT
LOCAL_ORCH_PORT="8092"    # BOTH `local-orch` and `local-sub` (one Inkling server, on demand)
# On demand since v1.56.0 (#8): $LOCAL_ORCH_PORT is held by a small supervisor
# (front/ferry_local_ondemand.py) that costs no GPU memory while idle. The first
# inference request starts mlx_vlm.server on the INTERNAL $LOCAL_ORCH_BACKEND_PORT,
# and $LOCAL_IDLE_SECS with nothing in flight stops it again. 8093 was the
# separate `local-sub` backend until v1.55.0; it is reused here because it is
# already reserved (relay) and freed (`ferry down`). Loopback only.
LOCAL_ORCH_BACKEND_PORT="8093"
# ($LOCAL_IDLE_SECS and $LOCAL_START_TIMEOUT are set after secrets.env loads, below.)
# Dedicated door for the schematron extraction lane (`ferry up --schematron`):
# a scraper workload targets :8094 while the stack keeps :8090, so neither
# door's restarts can disturb the other. 8094 is the one gap left in the
# 8090-8099 block (only scripts/bench-spec-ab.py ever borrows it, ad hoc).
SCHEMATRON_PORT="${FERRY_SCHEMATRON_PORT:-8094}"
# 8100 was the `local-schematron` MLX backend in v1.36.0 to v1.54.0. The
# lane runs off-box since v1.55.0, so nothing listens there any more; `ferry
# down` and the relay still treat it as reserved for upgraded hosts.
# NOTE: 8091 is deliberately skipped — `ferry dash` binds it. The stack and the
# dashboard are meant to run together, so the lanes start above it.

# ---- The five served lanes ----
# Lane names are the STABLE contract clients bind to; the model behind a lane is
# swappable without touching a single client config.
#
#   heavy        -> GPT-5.6 Sol via the ChatGPT subscription, no fallback chain
#                   (legacy names `orch`/`orchestrator` still resolve to it)
#   flash        -> ~google/gemini-flash-latest via OpenRouter (currently
#                   Gemini 3.8 Flash), xhigh reasoning, Terra fallback
#   super-flash  -> Gemini Flash Latest via OpenRouter, minimal reasoning for
#                   compaction/title/summary; Gemini-only, no model fallback
#   local-orch   -> Inkling 2 Mini (MLX 4-bit) on the host GPU (+ DSpark draft)
#   local-sub    -> the SAME Inkling server: both names front one MLX process
#   schematron   -> OpenRouter schematron-v2-turbo (HTML→JSON), off-box since v1.55.0
#
# The cloud lanes live in the litellm route config; the local lanes are the
# MLX servers this script launches, wired into that same config as
# openai-compatible backends on 127.0.0.1.

# The LOCAL model (v1.55.0): Inkling 2 Mini, MLX 4-bit, ~16GB of weights.
# ONE mlx_vlm.server serves it, and both local lane names (`local-orch` and
# `local-sub`) front that one process: the names are the client contract, the
# model behind them is not. It replaced two separate lanes (Qwen3.8-27B-nvfp4 +
# MTP on local-orch, Nemotron 3 Nano 30B on local-sub), which kept ~33GB
# resident across two processes; Inkling peaks around 22GB on its own.
#
# Speculative decoding: a DSpark drafter built from the base checkpoint's own
# MTP head (`mlx_vlm.split_mtp` over thinkingmachines/Inkling-2-Mini's
# mtp.safetensors; no published MLX drafter exists, so `ferry install` builds
# it). Draft block size 5 measured best (2026-12-03, mlx-vlm 0.8.1, 1.9k-token
# prompt, 3 runs each): no draft 33-41 tok/s, block 4 ~59-61, block 5 ~62,
# block 6 ~57, block 8 ~49 in-process; 55.7 tok/s through mlx_vlm.server at
# block 5. The drafter's own config says block 8, so the launch line must pass
# --draft-block-size explicitly.
LOCAL_MODEL_ORCH="${LOCAL_MODEL_ORCH:-lmstudio-community/Inkling-2-Mini-MLX-4bit}"
# The mlx-vlm the local lane is verified against (`ferry install` pins it).
MLX_VLM_VERSION="0.8.1"
LOCAL_DRAFT_SOURCE="${LOCAL_DRAFT_SOURCE:-thinkingmachines/Inkling-2-Mini}"
# A BUILT artifact, not an HF id, so it lives in ferry's own data dir rather
# than the HF cache. Override with LOCAL_DRAFT_ORCH; set it to "" to serve the
# model with no draft at all.
LOCAL_DRAFT_ORCH="${LOCAL_DRAFT_ORCH-${XDG_DATA_HOME:-$HOME/.local/share}/llm-ferry/drafters/Inkling-2-Mini-DSpark}"
LOCAL_DRAFT_BLOCK_ORCH="${LOCAL_DRAFT_BLOCK_ORCH-5}"

# `local-sub` is a NAME, not a second model: it rides the same server.
LOCAL_MODEL_SUB="$LOCAL_MODEL_ORCH"

# The `schematron` extraction lane ran ON-MACHINE in v1.36.0 to v1.54.0
# (Schematron-8B 8-bit MLX on :8100). v1.55.0 made Inkling 2 Mini the only
# local model, so `schematron` is now a cloud deployment in the route config
# (OpenRouter schematron-v2-turbo) and ferry launches nothing for it.

# Back-compat: the single-lane `--local` flag predates the stack and still means
# "serve the local orchestrator model on its own".
LOCAL_MODEL="$LOCAL_MODEL_ORCH"
LOCAL_DRAFT="$LOCAL_DRAFT_ORCH"

# KV-cache memory governor (measured 2026-08-25, 128GB M5 Max): the stock launch
# kept the full fp16 KV of EVERY request in the APC prefix cache — one 121k-token
# opencode session peaked the server at 97GB phys_footprint (GPU wired ceiling is
# ~90-100GB on a 128GB Mac => the "caps out around 30k tokens" wall under
# concurrent agents; `ps` RSS is blind to this, use `footprint <pid>`). With
# 4-bit KV + a bounded APC pool + a concurrent-seq cap, the SAME session peaked
# 56GB, idled at 35GB, and decoded ~60% faster (32 vs 20 tok/s at 64k context).
# Set any of these to "" to drop the flag from the launch line.
#
# STACK MODE runs the one local MLX server (Inkling, ~16GB of resident weights
# before any KV).
# That is a deliberate choice for best single-lane latency; the tradeoff is that
# simultaneously-busy deep-context lanes CAN approach the wired ceiling. Watch it
# with `ferry status`, and shrink a lane by exporting the per-lane overrides below.
LOCAL_KV_BITS="4"         # --kv-bits: 4-bit KV cache quant (weights keep their own quant)
LOCAL_MAX_KV="131072"     # --max-kv-size: prompt+max_tokens over this => clean 400, not OOM
LOCAL_MAX_SEQS="4"        # --max-num-seqs: max concurrent sequences (subagent fan-out)
LOCAL_APC_BLOCKS="512"    # APC_NUM_BLOCKS: retained prefix-pool size (x16 tokens)

# Per-lane overrides: export any of these to govern ONE server without touching
# the other (e.g. LOCAL_ORCH_MAX_KV=32768 to shrink the local lane's context).
#
# The local server runs speculative decoding + UNQUANTIZED KV @64k. Draft-verify
# and a quantized cache do not mix (measured 2026-08-25 on the previous model:
# turn 2 of every conversation 500'd with tuple keys / AttributeError), so the
# kv-bits flag stays off while a draft is set. To serve without the draft:
# LOCAL_DRAFT_ORCH="" (then LOCAL_ORCH_KV_BITS=4 is safe again). max-num-seqs
# stays 4: `local-sub` fan-out shares this server now, so concurrent agents
# queue here rather than on a second process.
LOCAL_ORCH_KV_BITS="${LOCAL_ORCH_KV_BITS-}"
LOCAL_ORCH_MAX_KV="${LOCAL_ORCH_MAX_KV:-65536}"
LOCAL_ORCH_MAX_SEQS="${LOCAL_ORCH_MAX_SEQS:-$LOCAL_MAX_SEQS}"
LOCAL_ORCH_APC_BLOCKS="${LOCAL_ORCH_APC_BLOCKS:-$LOCAL_APC_BLOCKS}"

# Snapshot cache of the local server. Inkling saves whole-chat snapshots, not
# prefix blocks (mlx-vlm's checkpoint strategy), so APC_NUM_BLOCKS above never
# fills for it. mlx-vlm keeps 2 snapshot slots and saves up to 2 snapshots per
# request (one in between), so one cold read of a chat fills both and the next
# chat pushes it out: two chats taking turns reread each other in full.
# Measured on a 128GB M5 Max, two chats (40k and 25k) taking 13 turns:
#   defaults (2 slots)                      7 of 11 returns reread, 300-316 s
#   8 slots, in-between off, 16 GB limit    0 of 11 reread, 104 s, +7 GB peak
# With in-between snapshots off each request saves one, so 8 slots hold the
# last 8 turns across all chats. Empty (the default) leaves mlx-vlm's own
# value; 0 is a real value for the interval (off), so it is passed through.
LOCAL_ORCH_CHECKPOINT_ENTRIES="${LOCAL_ORCH_CHECKPOINT_ENTRIES-}"   # APC_CHECKPOINT_ENTRIES: snapshot slots
LOCAL_ORCH_CHECKPOINT_INTERVAL="${LOCAL_ORCH_CHECKPOINT_INTERVAL-}" # APC_CHECKPOINT_INTERVAL_TOKENS: 0 = no in-between snapshot
LOCAL_ORCH_APC_MEMORY_GB="${LOCAL_ORCH_APC_MEMORY_GB-}"             # APC_MEMORY_MAX_GB: snapshot memory limit

# The window GET /v1/ferry/info reports to LAN peers, which size their own chat
# limit from it. Empty means LOCAL_ORCH_MAX_KV. Set it to keep peers on a
# smaller chat limit than the server's window (the server summarizes a chat
# by itself at 3/4 of its window, so a bigger window moves that stall later).
LOCAL_ORCH_PEER_WINDOW="${LOCAL_ORCH_PEER_WINDOW-}"

# ---- Several local models side by side ----
# The built-in model has a name too: it answers as lane `local-<name>` as well
# as local-orch/local-sub (a route-config alias of the same server). Lower-case
# letters and digits, words joined by single hyphens (inkling-mini).
LOCAL_ORCH_NAME="${LOCAL_ORCH_NAME:-inkling}"
# Extra models, space-separated names ([a-z0-9]+, no hyphens: each maps to the
# LOCAL_<K>_* variable names). Each one gets its own
# on-demand supervisor and lane `local-<name>`. Per name N, with K = N in
# upper case:
#   LOCAL_<K>_MODEL         HF id (required)
#   LOCAL_<K>_PORT          supervisor port, what the route config points at (required)
#   LOCAL_<K>_BACKEND_PORT  internal mlx_vlm.server port (required)
#   LOCAL_<K>_GB            peak memory estimate in GB (required)
#   LOCAL_<K>_BIN           dir holding this model's mlx_vlm.server (another
#                           mlx-vlm version); empty = the one on PATH
#   LOCAL_<K>_DRAFT, _DRAFT_BLOCK, _KV_BITS, _MAX_KV (default $LOCAL_MAX_KV),
#   _MAX_SEQS (default $LOCAL_MAX_SEQS), _APC_BLOCKS, _CHECKPOINT_ENTRIES,
#   _CHECKPOINT_INTERVAL, _APC_MEMORY_GB: as for local-orch; empty drops the flag.
# Suggested ports for the first extra model: 8102 (supervisor) and 8103
# (backend). Empty (the default) leaves the stack exactly as it was.
# The per-model values are read when used, so secrets.env can set them too.
LOCAL_EXTRA_MODELS="${LOCAL_EXTRA_MODELS-}"
# Peak GB estimate of the built-in server, for the memory guard.
LOCAL_ORCH_GB="${LOCAL_ORCH_GB:-36}"
# The most RAM one local model may need (only one is loaded at a time). Empty = 60% of this machine's RAM
# (sysctl hw.memsize), rounded down; see _ferry_local_ram_budget.
LOCAL_RAM_BUDGET_GB="${LOCAL_RAM_BUDGET_GB-}"
# Where the supervisors keep their memory guard entries (only with extras).
LOCAL_GUARD_DIR="${XDG_STATE_HOME:-$HOME/.local/state}/llm-ferry/local-guard"

# _ferry_local_ram_budget: print the shared budget in GB.
_ferry_local_ram_budget() {
  if [[ -n "$LOCAL_RAM_BUDGET_GB" ]]; then
    print -r -- "$LOCAL_RAM_BUDGET_GB"
    return 0
  fi
  local bytes="" rc=0 kb=""
  bytes=$(sysctl -n hw.memsize 2>/dev/null) || rc=$?
  if [[ "$bytes" != <-> ]]; then
    kb=$(awk '/^MemTotal:/ {print $2}' /proc/meminfo 2>/dev/null) || kb=""
    [[ "$kb" == <-> ]] && bytes=$(( kb * 1024 ))
  fi
  if [[ "$bytes" != <-> ]]; then
    echo "Error: cannot read this machine's RAM size; set LOCAL_RAM_BUDGET_GB." >&2
    return 1
  fi
  print -r -- $(( bytes * 6 / 10 / 1073741824 ))
}

# _ferry_local_var <name> <SUFFIX>: print LOCAL_<NAME>_<SUFFIX> (empty if unset).
_ferry_local_var() {
  local v="LOCAL_${(U)1}_$2"
  print -r -- "${(P)v-}"
}

# _ferry_local_models_check: validate LOCAL_EXTRA_MODELS and every model's
# settings. Prints each problem as an "Error:" line on stderr and returns 1 if
# there is any; returns 0 (silently) for a valid or empty list.
_ferry_local_models_check() {
  local -a errs=() names=() used=()
  local n k p v budget="" rc=0 bin
  local -A owner=()
  budget=$(_ferry_local_ram_budget) || rc=$?
  if (( rc )); then
    errs+=("cannot work out the memory budget; set LOCAL_RAM_BUDGET_GB")
    budget=""
  elif [[ "$budget" != <->(|.<->) ]]; then
    errs+=("LOCAL_RAM_BUDGET_GB must be a number of GB, not '$budget'")
    budget=""
  fi
  if [[ ! "$LOCAL_ORCH_NAME" =~ '^[a-z0-9]+(-[a-z0-9]+)*$' ]]; then
    errs+=("LOCAL_ORCH_NAME '$LOCAL_ORCH_NAME' must be lower-case letters and digits, words joined by single hyphens")
  fi
  if [[ "$LOCAL_ORCH_GB" != <->(|.<->) ]]; then
    errs+=("LOCAL_ORCH_GB must be a number of GB, not '$LOCAL_ORCH_GB'")
  elif [[ -n "$budget" && -n "${LOCAL_EXTRA_MODELS:-}" ]] && (( LOCAL_ORCH_GB > budget )); then
    errs+=("local-$LOCAL_ORCH_NAME needs ${LOCAL_ORCH_GB} GB, more than the ${budget} GB budget")
  fi
  # Ports ferry already owns. 8091 is the dashboard; 8093 is local-orch's
  # backend; 8100 is the retired local-schematron port, still reserved.
  for p in "$PORT" 8091 "$SHARE_PORT" "$HF_PORT" "$PROXY_PORT" "$LOCAL_ORCH_PORT" 8093 8100 \
           "$SCHEMATRON_PORT" "$RELAY_PORT" "${VNC_PORT:-8099}"; do
    [[ -n "$p" ]] && owner[$p]="ferry itself"
  done
  for n in ${=LOCAL_EXTRA_MODELS}; do
    if [[ ! "$n" =~ ^[a-z0-9]+$ ]]; then
      errs+=("LOCAL_EXTRA_MODELS: '$n' is not a valid name (lower-case letters and digits only)")
      continue
    fi
    if (( ${names[(Ie)$n]} )); then
      errs+=("LOCAL_EXTRA_MODELS lists '$n' twice")
      continue
    fi
    if [[ "$n" == "$LOCAL_ORCH_NAME" || "$n" == orch || "$n" == sub ]]; then
      errs+=("LOCAL_EXTRA_MODELS: lane local-$n is already the built-in model")
      continue
    fi
    names+=("$n")
    k="${(U)n}"
    for v in MODEL PORT BACKEND_PORT GB; do
      [[ -z "$(_ferry_local_var "$n" "$v")" ]] && errs+=("local-$n: LOCAL_${k}_$v is not set")
    done
    for v in PORT BACKEND_PORT; do
      p="$(_ferry_local_var "$n" "$v")"
      [[ -z "$p" ]] && continue
      if [[ "$p" != <-> ]] || (( p < 1 || p > 65535 )); then
        errs+=("local-$n: LOCAL_${k}_$v '$p' is not a port number")
      elif [[ -n "${owner[$p]-}" ]]; then
        errs+=("local-$n: LOCAL_${k}_$v :$p collides with ${owner[$p]}")
      else
        owner[$p]="LOCAL_${k}_$v"
      fi
    done
    v="$(_ferry_local_var "$n" GB)"
    if [[ -n "$v" ]]; then
      if [[ "$v" != <->(|.<->) ]]; then
        errs+=("local-$n: LOCAL_${k}_GB must be a number of GB, not '$v'")
      elif [[ -n "$budget" ]] && (( v > budget )); then
        errs+=("local-$n needs ${v} GB, more than the ${budget} GB budget")
      fi
    fi
    bin="$(_ferry_local_var "$n" BIN)"
    if [[ -n "$bin" && ! -x "$bin/mlx_vlm.server" ]]; then
      errs+=("local-$n: LOCAL_${k}_BIN has no executable mlx_vlm.server ($bin)")
    fi
  done
  (( ${#errs} )) || return 0
  local e
  for e in "${errs[@]}"; do
    print -r -- "Error: $e" >&2
  done
  return 1
}
MDNS_NAME="$(detect_mdns_name)"

# Default cloud model for `ferry serve --cloud`.
#
# This one HAS to be a real provider/model id, not a lane name: --cloud runs a
# bare `litellm --model "$DEFAULT_CLOUD_MODEL"` with no route config at all, so
# there is no lane table to resolve against. It rides OpenRouter deliberately —
# one env var (OPENROUTER_API_KEY) and the stock api_base.
#
# Was `gemini/gemini-3.7-flash` (as DEFAULT_GEMINI) until v1.8.4. v1.8.0 retired
# the multi-project Gemini key pool, so `--cloud` had been defaulting to a key
# the host no longer holds and failing its own preflight check.
#
# Was `openrouter/z-ai/glm-5.3-flash` from v1.8.4 until 2026-09-04, when the
# route config was simplified and the `flash` lane it mirrors moved to
# OpenRouter Gemini 3.8 Flash.
DEFAULT_CLOUD_MODEL="openrouter/google/gemini-3.8-flash"

# Route mode: serve multiple models (orchestrator + failover workers) from a litellm config
DEFAULT_ROUTE_CONFIG="$HOME/.config/ferry/litellm.yaml"
ROUTE_TEMPLATE="$APP_DIR/litellm-route-example.yaml"

# Robust local IP discovery (OS-aware; see detect_lan_ip near the top of this
# script). macOS keeps the RFC-1918-prioritizing ifconfig parse; Linux uses the
# iproute2 path since ifconfig is often absent on Ubuntu.
get_lan_ip() {
  detect_lan_ip
}
LAN_IP=$(get_lan_ip)

# Dual-Mode Configuration: Detect if running on a Client laptop
CLIENT_MODE=0
CLIENT_HOST=""
CLIENT_PORT="8090"
CLIENT_SHARE_PORT="8095"
# v1.22.0: optional litellm master_key (LITELLM_MASTER_KEY) on the front door.
# Absent => the generators bake the legacy 'local' bearer, so a keyless LAN
# setup is unchanged. Held in a variable, never echoed.
CLIENT_MASTER_KEY=""
# v1.26.0: CLIENT_NAME identifies this caller to the front door's fleet
# resolver (X-Ferry-Client). On the host it is the literal 'host', matching
# the loopback identity the front door already assigns; on a client it comes
# from client.json's 'name', falling back to the short hostname (lower-cased)
# so a profile bootstrapped before this field existed still resolves an
# identity.
CLIENT_NAME="host"

CLIENT_CONF="$HOME/.config/ferry/client.json"
if [[ -f "$CLIENT_CONF" ]]; then
  CLIENT_MODE=1
  CLIENT_HOST=$(python3 -c "import json, os; print(json.load(open(os.path.expanduser('$CLIENT_CONF'))).get('host', ''))" 2>/dev/null || echo "")
  CLIENT_PORT=$(python3 -c "import json, os; print(json.load(open(os.path.expanduser('$CLIENT_CONF'))).get('port', '8090'))" 2>/dev/null || echo "8090")
  CLIENT_SHARE_PORT=$(python3 -c "import json, os; print(json.load(open(os.path.expanduser('$CLIENT_CONF'))).get('share_port', '8095'))" 2>/dev/null || echo "8095")
  # v1.39.0: a per-device api_key (fk-…) wins over a legacy master_key.
  CLIENT_MASTER_KEY=$(python3 -c "import json, os; c = json.load(open(os.path.expanduser('$CLIENT_CONF'))); print(c.get('api_key') or c.get('master_key') or '')" 2>/dev/null || echo "")
  CLIENT_NAME=$(python3 -c "import json, os; print(json.load(open(os.path.expanduser('$CLIENT_CONF'))).get('name') or '')" 2>/dev/null || echo "")
  [[ -z "$CLIENT_NAME" ]] && CLIENT_NAME=$(hostname -s 2>/dev/null | tr 'A-Z' 'a-z')
fi

# Logging locations (Host Mode only)
LOG_DIR="${TMPDIR:-/tmp}/ferry-logs"
mkdir -p "$LOG_DIR"
LOCAL_LOG="$LOG_DIR/local-gpu-$PORT.log"
CLOUD_LOG="$LOG_DIR/cloud-proxy-$PORT.log"
# Stack mode gives the MLX server its own log, apart from the front door's.
LOCAL_ORCH_LOG="$LOG_DIR/local-orch-$LOCAL_ORCH_PORT.log"
# The on-demand supervisor's own log (starts, idle stops, refusals).
LOCAL_ONDEMAND_LOG="$LOG_DIR/local-ondemand-$LOCAL_ORCH_PORT.log"
SHARE_LOG="$LOG_DIR/share-$SHARE_PORT.log"

# Client telemetry (`ferry msg` / `ferry log` -> the share server's /hq) lands here.
# NOT under $LOG_DIR: this one must outlive the checkout the share server was
# launched from and the temp dir the lane logs live in, so `ferry inbox` can still
# read it after a worktree is removed (v1.8.10). The share server's embedded handler
# carries this same path as a literal, because it runs as its own process — a test
# pins the two spellings together.
HQ_LOG="$HOME/.config/ferry/client_logs.txt"

# Reverse-expose state. The token is the only thing separating "a client of yours"
# from "anything that can reach the LAN", so it is 0600 and never logged. The
# published-ports file is what `ferry status` reads, written atomically by the
# relay so a status read never catches it half-written.
RELAY_TOKEN_FILE="$HOME/.config/ferry/relay-token"
RELAY_STATE_FILE="$HOME/.config/ferry/relay-published.json"
RELAY_LOG="$LOG_DIR/relay-$RELAY_PORT.log"
# The relay's remembered --bind list (symbolic: lan,zerotier stays lan,zerotier and is
# resolved at each start). Absent = 0.0.0.0, every interface.
RELAY_BIND_FILE="$HOME/.config/ferry/relay-bind"

# `ferry expose-tmux` without Remote Login: the client runs its OWN sshd as an
# ordinary user (no sudo) on a free high port, and trusts only the host's ferry
# key. The host mints that key (TMUX_KEY_FILE, with a .pub beside it) when its relay
# starts and serves the PUBLIC half to clients (`op: hostkey`). TMUX_SSHD_DIR holds
# the client's sshd state: a stable host key, authorized_keys, sshd_config, pid, log.
TMUX_KEY_FILE="$HOME/.config/ferry/tmux_ed25519"
TMUX_SSHD_DIR="$HOME/.config/ferry/tmux-sshd"

# Browser VNC viewer (`ferry serve-vnc`): noVNC served from the host plus a
# WebSocket->TCP bridge onto ports the relay has published as kind=vnc.
VNC_PORT="8099"
VNC_LOG="$LOG_DIR/vnc-$VNC_PORT.log"

# Default PUBLIC port `ferry expose-tmux` asks the relay for (the client's sshd is
# on 22, which the relay refuses: public ports are 1024+). Deliberately NOT in the
# relay's reserved list, or clients could not publish on it.
TMUX_PORT="8101"
NOVNC_VERSION="1.7.0"
NOVNC_URL="${FERRY_NOVNC_URL:-https://github.com/novnc/noVNC/archive/refs/tags/v$NOVNC_VERSION.tar.gz}"
NOVNC_SHA256="${FERRY_NOVNC_SHA256:-b1003a11b6e6e8d8f7f5e5586daae7f8ca651d8aee0aa155ff9ac841c48f52c6}"
NOVNC_DIR="$HOME/.config/ferry/novnc"

# Load local secrets if present (e.g. GEMINI_API_KEY). Export the variable in your
# shell, or drop it in ~/.config/ferry/secrets.env — never commit real API keys.
if [[ -f "$HOME/.config/ferry/secrets.env" ]]; then
  source "$HOME/.config/ferry/secrets.env" >/dev/null 2>&1 || true
fi

# The on-demand local lane's bounds (v1.56.0, #8). Resolved here, after
# secrets.env, so FERRY_LOCAL_IDLE_SECS / FERRY_LOCAL_START_TIMEOUT work from
# that file as well as from the shell.
LOCAL_IDLE_SECS="${FERRY_LOCAL_IDLE_SECS:-300}"        # stop the model after 5 min idle
LOCAL_START_TIMEOUT="${FERRY_LOCAL_START_TIMEOUT:-600}" # a cold load is tens of seconds

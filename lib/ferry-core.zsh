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
# there and fans out to the cloud lanes plus the two MLX backends below, which
# listen on their own ports and are NOT meant to be addressed directly by clients.
PORT="8090"               # litellm front door — the single LAN endpoint
SHARE_PORT="${FERRY_SHARE_PORT:-8095}"
HF_PORT="8096"
PROXY_PORT="8097"
RELAY_PORT="${FERRY_RELAY_PORT:-8098}"         # reverse-expose control port — clients dial IN to publish OUT
LOCAL_ORCH_PORT="8092"    # MLX backend for the `local-orch` lane
LOCAL_SUB_PORT="8093"     # MLX backend for the `local-sub` lane
# Dedicated door for the schematron extraction lane (`ferry up --schematron`):
# a scraper workload targets :8094 while the stack keeps :8090, so neither
# door's restarts can disturb the other. 8094 is the one gap left in the
# 8090-8099 block (only scripts/bench-spec-ab.py ever borrows it, ad hoc).
SCHEMATRON_PORT="${FERRY_SCHEMATRON_PORT:-8094}"
# MLX backend for the `local-schematron` lane (v1.36.0). 8100, not a gap in the
# 8090-8099 block: that block is FULL — 8090 front, 8091 dash, 8092/8093 the two
# older MLX lanes, 8094 the schematron door, 8095 share, 8096 HF, 8097 proxy,
# 8098 relay, 8099 VNC. So the ferry range continues upward at 8100 rather than
# reaching below the front door.
LOCAL_SCHEMATRON_PORT="${FERRY_LOCAL_SCHEMATRON_PORT:-8100}"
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
#   local-orch   -> Qwen3.8-27B-nvfp4 on the host GPU (+ MTP speculative draft)
#   local-sub    -> NVIDIA Nemotron 3 Nano 30B A3B NVFP4 on the host GPU
#   schematron   -> Schematron-8B 8-bit MLX on the host GPU (HTML→JSON)
#
# The cloud lanes live in the litellm route config; the three local lanes are the
# MLX servers this script launches, wired into that same config as
# openai-compatible backends on 127.0.0.1.

# Local ORCHESTRATOR lane — the "smart" local model: dense-ish 27B at nvfp4.
# MTP speculative decoding ON with UNQUANTIZED KV @64k (see the per-lane note
# below for the crash that rules out draft+quantized-KV).
LOCAL_MODEL_ORCH="mlx-community/Qwen3.8-27B-nvfp4"
LOCAL_DRAFT_ORCH="mlx-community/Qwen3.8-27B-MTP-8bit"

# Local SUBAGENT lane — nemotron_h hybrid MoE (6/52 full-attention layers, 2 KV
# heads) => ~6KB KV/token and ~3B active params, so several concurrent subagents
# stay fast and cheap on memory. No MTP draft is published for it -> no
# --draft-model on this lane.
LOCAL_MODEL_SUB="mlx-community/NVIDIA-Nemotron-3-Nano-30B-A3B-NVFP4"
LOCAL_DRAFT_SUB=""

# Local EXTRACTION lane (v1.36.0) — the `schematron` lane runs ON-MACHINE.
# Schematron-8B (a llama-arch fine-tune of Llama-3.1-8B specialised for
# HTML→JSON structured extraction) at 8-bit MLX quant: ~8.5GB of weights, 32
# layers, GQA with 8 KV heads x 128 head dim, 128k context. No MTP draft is
# published for it -> no --draft-model on this lane.
#
# The PROMPT CONTRACT is the CLIENT's job, not ferry's. Schematron expects the
# JSON schema INSIDE the user message (system "You are a helpful assistant";
# user = "You are going to be given a JSON schema ... The schema is as
# follows:\n\n<schema>\n\nHere is the HTML page:\n\n<html>\n\nMAKE SURE ITS
# VALID JSON."). ferry fronts the model verbatim and never rewrites prompts —
# cdp-toolkit's extract_page is the caller that builds that shape.
LOCAL_MODEL_SCHEMATRON="pchamart/schematron8B-mlx-8bit"
LOCAL_DRAFT_SCHEMATRON=""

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
# STACK MODE runs ALL THREE local lanes at these same generous settings (~15GB +
# ~18GB + ~8.5GB of resident weights before any KV — v1.36.0 added the third).
# That is a deliberate choice for best single-lane latency; the tradeoff is that
# simultaneously-busy deep-context lanes CAN approach the wired ceiling. Watch it
# with `ferry status`, and shrink a lane by exporting the per-lane overrides below.
LOCAL_KV_BITS="4"         # --kv-bits: 4-bit KV cache quant (weights stay nvfp4)
LOCAL_MAX_KV="131072"     # --max-kv-size: prompt+max_tokens over this => clean 400, not OOM
LOCAL_MAX_SEQS="4"        # --max-num-seqs: max concurrent sequences (subagent fan-out)
LOCAL_APC_BLOCKS="512"    # APC_NUM_BLOCKS: retained prefix-pool size (x16 tokens)

# Per-lane overrides — export any of these to govern ONE lane without touching the
# other (e.g. LOCAL_SUB_MAX_KV=65536 to shrink the subagent lane's context budget).
#
# local-orch runs MTP speculative decoding + UNQUANTIZED KV @64k (measured
# 2026-08-25): the draft-verify path crashes on any quantized cache (tuple keys,
# AttributeError — turn 2 of every conversation 500s), but draft + full KV is
# stable (3/3 cache-hit requests 200) and decodes ~53% faster (37.8 vs 24.8
# tok/s). Full KV @64k = 16GB (256KB/token, 64 layers x 4 kv heads x 256 dim).
# To revert to the quantized no-draft lane: LOCAL_DRAFT_ORCH="" + kv-bits 4.
LOCAL_ORCH_KV_BITS=""
LOCAL_ORCH_MAX_KV="65536"
LOCAL_ORCH_MAX_SEQS="${LOCAL_ORCH_MAX_SEQS:-$LOCAL_MAX_SEQS}"
LOCAL_ORCH_APC_BLOCKS="${LOCAL_ORCH_APC_BLOCKS:-$LOCAL_APC_BLOCKS}"
LOCAL_SUB_KV_BITS="${LOCAL_SUB_KV_BITS:-$LOCAL_KV_BITS}"
LOCAL_SUB_MAX_KV="${LOCAL_SUB_MAX_KV:-$LOCAL_MAX_KV}"
LOCAL_SUB_MAX_SEQS="${LOCAL_SUB_MAX_SEQS:-$LOCAL_MAX_SEQS}"
LOCAL_SUB_APC_BLOCKS="${LOCAL_SUB_APC_BLOCKS:-$LOCAL_APC_BLOCKS}"
# local-schematron runs UNQUANTIZED KV at the model's full 128k context. The
# arithmetic is why that is affordable: 32 layers x 8 kv heads x 128 head dim x
# 2 (K and V) x 2 bytes = 131 KB/token, so a full 128k stream is ~17GB of KV in
# the worst case and a realistic single-page extraction is a small fraction of
# that. Quantizing the cache would buy little and cost extraction fidelity on a
# lane whose entire job is verbatim copying out of the prompt. max-num-seqs is
# 2, not 4: this lane's prompts are whole HTML pages (deep prefill, shallow
# decode), so admitting many concurrent extractions grows KV far faster than it
# grows throughput.
LOCAL_SCHEMATRON_KV_BITS=""
LOCAL_SCHEMATRON_MAX_KV="${LOCAL_SCHEMATRON_MAX_KV:-131072}"
LOCAL_SCHEMATRON_MAX_SEQS="${LOCAL_SCHEMATRON_MAX_SEQS:-2}"
LOCAL_SCHEMATRON_APC_BLOCKS="${LOCAL_SCHEMATRON_APC_BLOCKS:-$LOCAL_APC_BLOCKS}"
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
# Stack mode gives each MLX lane its own log so a crash is attributable to a lane.
LOCAL_ORCH_LOG="$LOG_DIR/local-orch-$LOCAL_ORCH_PORT.log"
LOCAL_SUB_LOG="$LOG_DIR/local-sub-$LOCAL_SUB_PORT.log"
LOCAL_SCHEMATRON_LOG="$LOG_DIR/local-schematron-$LOCAL_SCHEMATRON_PORT.log"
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

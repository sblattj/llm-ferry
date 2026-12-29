#!/bin/zsh
# host-bootstrap.sh — Bootstraps a new Mac to become a high-performance LAN inference host.
# Sets up uv, installs mlx-vlm, and prepares the workspace. The ~16 GB local
# MLX model (and its built drafter) is OPT-IN: pass --with-local (or set FERRY_LOCAL=1, in the shell or in
# ~/.config/ferry/secrets.env) to download them; otherwise none is fetched.

set -eu

with_local=0
[[ "${FERRY_LOCAL:-}" == "1" ]] && with_local=1
if [[ -f "$HOME/.config/ferry/secrets.env" ]] \
   && grep -qE '^[[:space:]]*(export[[:space:]]+)?FERRY_LOCAL=["'"'"']?1["'"'"']?[[:space:]]*$' "$HOME/.config/ferry/secrets.env" 2>/dev/null; then
  with_local=1
fi
for arg in "$@"; do
  case "$arg" in
    --with-local) with_local=1 ;;
    *) echo "host-bootstrap.sh: unexpected argument '$arg' (only --with-local is accepted)" >&2; exit 2 ;;
  esac
done

echo "================================================================="
echo "            BOOTSTRAPPING LLM-FERRY HOST MAC"
echo "================================================================="

# 1. Ensure Python 3 is available
if ! command -v python3 >/dev/null 2>&1; then
  echo ">>> Python 3 is required. Please install it (e.g., via Xcode command line tools or python.org)."
  exit 1
fi

# 2. Install UV (Ultra-fast python and tool installer) if missing
if ! command -v uv >/dev/null 2>&1; then
  echo ">>> 'uv' is not installed. Installing 'uv' via official installer..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  # Reload path to pick up uv
  export PATH="$HOME/.local/bin:$PATH"
  if ! command -v uv >/dev/null 2>&1; then
    echo ">>> Error: Could not locate 'uv' in PATH after installation."
    echo "    Please restart your terminal and run this bootstrap script again."
    exit 1
  fi
else
  echo ">>> 'uv' is already installed."
fi

# 3. Install mlx-vlm tool, pinned: the local lane (Inkling 2 Mini) and its
# drafter build need >= 0.8.1. Keep in sync with MLX_VLM_VERSION in lib/ferry-core.zsh.
MLX_VLM_VERSION="0.8.1"
echo ">>> Installing/Updating 'mlx-vlm==$MLX_VLM_VERSION' tool via uv..."
uv tool install "mlx-vlm==$MLX_VLM_VERSION" --with jinja2 --force

# 4. Install litellm for cloud proxying
# Pin litellm to the version the stack is verified against. 1.99.0 restamps the
# response `model` field to the client-requested lane name (the lane abstraction
# clients rely on) and uses fastapi's current get_flat_params API, so fastapi is
# deliberately NOT pinned (1.99.0 runs with 0.141+). Two non-default deps the
# proxy imports at runtime even in a no-DB setup:
#   prisma            — the auth-error handler imports it; without it an authed
#                       request 500s instead of 401ing. Required since v1.22.0.
#   prometheus_client — litellm's native /metrics (callbacks: ["prometheus"])
#                       crashes startup without it.
# The [proxy] extra is what pulls fastapi/uvicorn in the first place. It also
# pulls six packages ferry never loads, about half the install; the overrides
# file leaves them out and says what each one is for. uv splits that option on
# spaces, so it gets a relative path from inside the checkout.
echo ">>> Installing/Updating 'litellm' via uv..."
trim=()
[[ -f "${0:A:h}/front/litellm-overrides.txt" ]] && trim=(--overrides front/litellm-overrides.txt)
(cd "${0:A:h}" && uv tool install 'litellm[proxy]==1.99.0' --with 'prisma' --with 'prometheus_client' "${trim[@]}" --force)

# 5. Download high-performance default models (using hf tool if available, else huggingface-cli)
# Note: the LAN "ferry" transfer commands (offer/pull/get/send/receive) need no extra installs —
# they use python3 stdlib, curl, tar, and nc, all present on macOS. Only the EXPERIMENTAL
# `ferry pull --transport hf` (fetch through `ferry serve-hf`) uses the `hf`/`huggingface-cli`
# tool, which uv installs alongside mlx-vlm above.
if (( ! with_local )); then
echo ">>> Skipping local model downloads (local GPU lanes are opt-in)."
echo "    To fetch them: re-run with --with-local, or 'ferry install --with-local' (or set FERRY_LOCAL=1)."
else
echo ">>> Downloading the local model (~16GB) and building its drafter..."

download_model() {
  local model_id=$1
  if command -v hf >/dev/null 2>&1; then
    echo "    [hf] Downloading $model_id..."
    hf download "$model_id"
  else
    echo "    [huggingface-cli] Downloading $model_id..."
    uv run huggingface-cli download "$model_id"
  fi
}

# Keep these three in sync with LOCAL_MODEL_ORCH / LOCAL_DRAFT_SOURCE /
# LOCAL_DRAFT_ORCH in lib/ferry-core.zsh.
echo ">>> Fetching the local model: Inkling 2 Mini, MLX 4-bit (local-orch + local-sub)"
download_model "lmstudio-community/Inkling-2-Mini-MLX-4bit"

# The DSpark speculative drafter is BUILT from the base checkpoint's MTP head
# (mlx_vlm.split_mtp); only the four files the splitter reads are fetched.
# Keep in sync with _ferry_build_local_drafter in lib/ferry-install.zsh.
DRAFT_OUT="${XDG_DATA_HOME:-$HOME/.local/share}/llm-ferry/drafters/Inkling-2-Mini-DSpark"
if [[ -f "$DRAFT_OUT/model.safetensors" && -f "$DRAFT_OUT/config.json" ]]; then
  echo ">>> Local drafter already built: $DRAFT_OUT"
else
  echo ">>> Building the local drafter -> $DRAFT_OUT"
  draft_tmp="$(mktemp -d "${TMPDIR:-/tmp}/ferry-drafter.XXXXXX")"
  if hf download thinkingmachines/Inkling-2-Mini config.json mtp.safetensors tokenizer.json tokenizer_config.json --local-dir "$draft_tmp" >/dev/null \
     && mkdir -p "${DRAFT_OUT:h}" \
     && "$(uv tool dir)/mlx-vlm/bin/python" -m mlx_vlm.split_mtp --model "$draft_tmp" --output "$DRAFT_OUT"; then
    echo "    Built: $DRAFT_OUT"
  else
    echo "    (drafter build failed; the local lane serves without a draft until 'ferry install --with-local' succeeds)"
  fi
  rm -rf -- "${draft_tmp:?}"
fi
fi

# 6. Check and recommend VRAM adjustments
TOTAL_MEM_GB=$(sysctl -n hw.memsize 2>/dev/null | awk '{print int($1/1024/1024/1024)}')
echo ">>> System unified memory detected: ${TOTAL_MEM_GB}GB"
if [[ -n "$TOTAL_MEM_GB" && "$TOTAL_MEM_GB" -ge 64 ]]; then
  echo "    [RECOMMENDED] For Macs with >=64GB RAM, allocate more wired GPU limit:"
  echo "    sudo sysctl iogpu.wired_limit_mb=115000"
fi

# 7. Make all host scripts executable and link globally to ~/.local/bin/ferry
echo ">>> Making script files executable..."
chmod +x host-serve.sh status.sh host-share.sh ferry 2>/dev/null || true

echo ">>> Creating global symlink in ~/.local/bin/ferry..."
mkdir -p "$HOME/.local/bin"
ln -sfn "${0:A:h}/ferry" "$HOME/.local/bin/ferry"

echo "================================================================="
echo ">>> SUCCESS! Host is bootstrapped and the 'ferry' CLI is globally linked."
echo "    You can now run: ferry status  (or ferry --help) from any folder!"
echo "    Note: the front door's master key is LITELLM_MASTER_KEY in ~/.config/ferry/secrets.env;"
echo "    host-reset.sh generates it on first run — read it from there to hand it to clients."
echo "================================================================="

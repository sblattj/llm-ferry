
# ----------------- COMMANDS -----------------

# _ferry_build_local_drafter: build the local lane's DSpark speculative drafter.
#
# No MLX drafter for Inkling 2 Mini is published, but the base checkpoint ships
# its MTP head as a separate `mtp.safetensors`, and mlx-vlm (>= 0.8.1) turns
# that into a standalone drafter with `mlx_vlm.split_mtp`. This fetches ONLY the
# four files the splitter reads (~1 GB, not the ~50 GB bf16 checkpoint) into a
# temp dir, splits into $LOCAL_DRAFT_ORCH, and removes the temp dir.
#
# Idempotent: an existing drafter (model.safetensors + config.json) is kept, so
# re-running `ferry install` costs nothing. Fail-soft: a failed build leaves the
# lane serving without a draft (slower, still correct) and never fails the install.
_ferry_build_local_drafter() {
  local out="$LOCAL_DRAFT_ORCH" src="$LOCAL_DRAFT_SOURCE"
  if [[ -z "$out" ]]; then
    echo ">>> LOCAL_DRAFT_ORCH is empty: the local lane runs without a draft; nothing to build."
    return 0
  fi
  if [[ -f "$out/model.safetensors" && -f "$out/config.json" ]]; then
    echo ">>> Local drafter already built: $out"
    return 0
  fi
  local py
  py="$(uv tool dir 2>/dev/null)/mlx-vlm/bin/python"
  if [[ ! -x "$py" ]]; then
    echo "    (drafter build skipped: no mlx-vlm tool python at $py; the lane runs without a draft)"
    return 0
  fi
  local tmp
  tmp="$(mktemp -d "${TMPDIR:-/tmp}/ferry-drafter.XXXXXX")" || return 0
  echo ">>> Building the local drafter from $src (mtp.safetensors -> $out)..."
  local -a files=(config.json mtp.safetensors tokenizer.json tokenizer_config.json)
  local ok=1
  if command -v hf >/dev/null 2>&1; then
    hf download "$src" "${files[@]}" --local-dir "$tmp" >/dev/null || ok=0
  else
    uv run --with huggingface_hub huggingface-cli download "$src" "${files[@]}" --local-dir "$tmp" >/dev/null || ok=0
  fi
  if (( ok )); then
    mkdir -p "${out:h}"
    "$py" -m mlx_vlm.split_mtp --model "$tmp" --output "$out" || ok=0
  fi
  rm -rf -- "${tmp:?}"
  if (( ok )); then
    echo "    Built: $out"
  else
    echo "    (drafter build failed; the local lane serves without a draft until 'ferry install --with-local' succeeds)"
  fi
  return 0
}

cmd_install() {
  # Local models (~16 GB of MLX weights + a ~0.6 GB drafter) are OPT-IN: they download only with
  # `ferry install --with-local` or FERRY_LOCAL=1 (env or secrets.env).
  local with_local=0
  _ferry_local_enabled && with_local=1
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --with-local) with_local=1; shift ;;
      *)
        echo "ferry install: unexpected argument '$1' (see: ferry help install)" >&2
        exit 2
        ;;
    esac
  done

  echo "================================================================="
  echo "               PROVISIONING LLM-FERRY SYSTEM HOST"
  echo "================================================================="
  
  # Ensure uv is installed
  if ! command -v uv >/dev/null 2>&1; then
    echo ">>> Installing 'uv'..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
  else
    echo ">>> 'uv' is already installed."
  fi

  # Install mlx-vlm (macOS / Apple Silicon only — this is the local GPU serving path).
  # Pinned: the local lane's model (inkling2) and its drafter (split_mtp,
  # --draft-block-size) need >= 0.8.1, and an unpinned install drifts to
  # whatever shipped last night.
  if (( IS_MAC )); then
    echo ">>> Installing 'mlx-vlm==$MLX_VLM_VERSION' via uv..."
    uv tool install "mlx-vlm==$MLX_VLM_VERSION" --with jinja2 --force
  fi

  # Install litellm for cloud proxying.
  # Pin litellm to the version the stack is verified against. 1.99.0 restamps
  # the response `model` field to the client-requested lane name (the lane-name
  # abstraction clients rely on), uses fastapi's current get_flat_params API
  # (fastapi is deliberately NOT pinned — 1.99.0 runs with 0.141+), and needs
  # two non-default deps the proxy imports at runtime even in a no-DB setup:
  #   prisma            — the auth-error handler imports it (auth_exception_handler
  #                       -> db/exception_handler); without it an authed request
  #                       500s instead of 401ing. Required since v1.22.0.
  #   prometheus_client — litellm's native /metrics; without it, setting
  #                       `callbacks: ["prometheus"]` in litellm.yaml crashes
  #                       startup. Lets the observ Grafana stack chart per-model
  #                       usage, failures, and fallback events.
  # The [proxy] extra is what pulls fastapi/uvicorn in the first place. It also
  # pulls six packages ferry never loads, about half the install; the overrides
  # file leaves them out and says what each one is for. uv splits that option on
  # spaces, so it gets a relative path from inside the checkout.
  echo ">>> Installing 'litellm' via uv..."
  local -a trim=()
  [[ -f "$APP_DIR/front/litellm-overrides.txt" ]] && trim=(--overrides front/litellm-overrides.txt)
  (cd "$APP_DIR" && uv tool install 'litellm[proxy]==1.99.0' --with 'prisma' --with 'prometheus_client' "${trim[@]}" --force)

  # Download default local models (macOS only — Linux has no local MLX serving)
  # — and only on an explicit opt-in. mlx-vlm itself (a small tool install,
  # above) stays unconditional so `ferry up --with-local` works the moment the
  # operator opts in; the ~16 GB of weights and the drafter build do not.
  if (( IS_MAC && ! with_local )); then
    echo ">>> Skipping local model downloads (local GPU lanes are opt-in)."
    echo "    To fetch them: ferry install --with-local   (or set FERRY_LOCAL=1)"
  elif (( IS_MAC )); then
    echo ">>> Downloading default local models..."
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
    echo ">>> Fetching the local model: Inkling 2 Mini, MLX 4-bit (local-orch + local-sub)"
    download_model "$LOCAL_MODEL_ORCH"
    # The speculative drafter is BUILT, not downloaded; see the function's
    # comment. It needs the mlx-vlm installed above (split_mtp).
    _ferry_build_local_drafter
  else
    echo ">>> Linux detected: skipping mlx-vlm and local model downloads."
    echo "    Local GPU serving is macOS / Apple Silicon only. On Linux, serve via"
    echo "    'ferry up --route' / '--cloud' / '--model <id>' against a cloud endpoint."
    if ! command -v zsh >/dev/null 2>&1; then
      echo ">>> NOTE: 'zsh' is not installed (ferry is a zsh script). Install it with:"
      echo "      sudo apt install zsh"
    fi
    echo ">>> Recommended: 'avahi-daemon' so '.local' mDNS names resolve across the LAN:"
    echo "      sudo apt install avahi-daemon"
    echo "    'iproute2' provides the 'ip' command used for LAN IP detection:"
    echo "      sudo apt install iproute2"
  fi

  # The local-lane opencode guardrails. Clients get these from
  # client-bootstrap.sh; before this the host got them from nowhere at all.
  _ferry_install_opencode_guardrails

  # Same story one layer out: the opencode-cloud / opencode-local shell
  # wrappers were also client-bootstrap-only, so the host had the profile files
  # and no way to select between them.
  # Damaged markers in ~/.zshrc fail these two; the rest of the install still
  # runs, and the exit code says so.
  local rc_failed=0
  _ferry_install_host_wrappers || rc_failed=1

  # The claude-ferry / claude-ferry-local shell wrappers, same deal: clients
  # got them via client-bootstrap.sh, so the host needed its own copy pointed
  # at the local front door.
  if (( $+functions[_ferry_install_claude_wrappers] )); then
    _ferry_install_claude_wrappers 127.0.0.1 "$PORT" || rc_failed=1
  fi

  # Link globally to ~/.local/bin/ferry (+ the ferry-dash companion)
  echo ">>> Creating global symlinks in ~/.local/bin (ferry, ferry-dash)..."
  mkdir -p "$HOME/.local/bin"
  # FERRY_BIN_PATH, not $0: inside a function $0 is the function's name.
  # A client's single-file CLI already IS ~/.local/bin/ferry, and `ln -sfn` of a
  # path onto itself replaces the file with a link to itself.
  local link="$HOME/.local/bin/ferry"
  if [[ ! -L "$link" && "$link" -ef "$FERRY_BIN_PATH" ]]; then
    echo "    $link is this ferry itself; nothing to link."
  else
    ln -sfn "$FERRY_BIN_PATH" "$link"
    if [[ -f "$APP_DIR/ferry-dash" ]]; then
      ln -sfn "$APP_DIR/ferry-dash" "$HOME/.local/bin/ferry-dash"
    fi
  fi

  echo "================================================================="
  if (( IS_MAC )); then
    echo ">>> SUCCESS! 'ferry' CLI has been linked globally (macOS / Apple Silicon)."
    echo "    Local GPU serving, cloud proxy, route, dash, and LAN share are all available."
  else
    echo ">>> SUCCESS! 'ferry' CLI has been linked globally (Linux)."
    echo "    Available: cloud proxy, route, dash, client wiring, LAN share/transfer."
    echo "    Local GPU serving (--local) is macOS-only; use --route / --cloud / --model."
  fi
  echo "    Ensure ~/.local/bin is in your PATH. Run: ferry --help"
  echo "================================================================="
  if (( rc_failed )); then
    echo ">>> NOT done: the shell wrappers in ~/.zshrc (see the ERROR above)." >&2
    return 1
  fi
}

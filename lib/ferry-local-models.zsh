
# ---- Several local models side by side (LOCAL_EXTRA_MODELS) ----
#
# The registry and its validator live in ferry-core.zsh (LOCAL_EXTRA_MODELS,
# LOCAL_<K>_*, _ferry_local_models_check). This module launches, reloads and
# lists the extra models. Each extra model runs its own on-demand supervisor
# (front/ferry_local_ondemand.py) on LOCAL_<K>_PORT, and once any extra model
# is configured local-orch and every extra model share one memory guard in
# $LOCAL_GUARD_DIR that keeps at most one local model loaded at a time: a
# model about to load unloads the idle one first, or fails its request with a
# clear 503 while the other is busy (and a model bigger than
# $LOCAL_RAM_BUDGET_GB on its own never loads). With LOCAL_EXTRA_MODELS empty
# nothing here runs and the stack launches exactly as before.

# _ferry_local_extra_names: print the configured extra names that are valid,
# one per line (the validator reports the rest).
_ferry_local_extra_names() {
  local n
  for n in ${=LOCAL_EXTRA_MODELS:-}; do
    [[ "$n" =~ ^[a-z0-9]+$ ]] && print -r -- "$n"
  done
  return 0
}

# _ferry_local_extra_ports: every extra model's supervisor and backend port
# that is a number. Used by `ferry down` and the relay's reserved list, so it
# never validates and never fails.
_ferry_local_extra_ports() {
  local n p
  for n in $(_ferry_local_extra_names); do
    for p in "$(_ferry_local_var "$n" PORT)" "$(_ferry_local_var "$n" BACKEND_PORT)"; do
      [[ "$p" == <-> ]] && print -r -- "$p"
    done
  done
  return 0
}

# _ferry_local_banner_lines: the stack banner's lines for the alias and the extras.
# The lane column is 12 wide like the static lines above it; a longer lane
# (local-inkling-mini) runs past it, still one space before GPU.
_ferry_local_banner_lines() {
  local n
  printf '   %-12s GPU     %s\n' "local-$LOCAL_ORCH_NAME" "same server as local-orch"
  for n in $(_ferry_local_extra_names); do
    printf '   %-12s GPU     %s, loaded on demand\n' "local-$n" "$(_ferry_local_var "$n" MODEL)"
  done
}

# _ferry_local_start_orch_guarded: launch local-orch's supervisor with the
# memory guard on (the same settings as the plain launch, plus the guard).
_ferry_local_start_orch_guarded() {
  local budget="" rc=0 lane="local-orch"
  budget=$(_ferry_local_ram_budget) || rc=$?
  (( rc == 0 )) || return 1
  mkdir -p "$LOCAL_GUARD_DIR"
  _ferry_launch_local_ondemand "$lane" "$LOCAL_ORCH_PORT" "$LOCAL_ORCH_BACKEND_PORT" \
    "$LOCAL_ONDEMAND_LOG" "$LOCAL_ORCH_LOG" \
    "$LOCAL_MODEL_ORCH" "$LOCAL_DRAFT_ORCH" \
    "$LOCAL_ORCH_KV_BITS" "$LOCAL_ORCH_MAX_KV" "$LOCAL_ORCH_MAX_SEQS" "$LOCAL_ORCH_APC_BLOCKS" \
    "$LOCAL_DRAFT_BLOCK_ORCH" \
    "$LOCAL_ORCH_CHECKPOINT_ENTRIES" "$LOCAL_ORCH_CHECKPOINT_INTERVAL" "$LOCAL_ORCH_APC_MEMORY_GB" \
    "" "$LOCAL_ORCH_NAME" "$LOCAL_ORCH_GB" "$LOCAL_GUARD_DIR" "$budget"
}

# _ferry_local_start_extra <name> <budget_gb>: launch one extra model's supervisor.
_ferry_local_start_extra() {
  local n="$1" budget="$2"
  local port bport model max_kv max_seqs
  port="$(_ferry_local_var "$n" PORT)"
  bport="$(_ferry_local_var "$n" BACKEND_PORT)"
  model="$(_ferry_local_var "$n" MODEL)"
  max_kv="$(_ferry_local_var "$n" MAX_KV)"
  max_seqs="$(_ferry_local_var "$n" MAX_SEQS)"
  mkdir -p "$LOCAL_GUARD_DIR"
  _ferry_launch_local_ondemand "local-$n" "$port" "$bport" \
    "$LOG_DIR/local-ondemand-$port.log" "$LOG_DIR/local-$n-$bport.log" \
    "$model" "$(_ferry_local_var "$n" DRAFT)" \
    "$(_ferry_local_var "$n" KV_BITS)" "${max_kv:-$LOCAL_MAX_KV}" "${max_seqs:-$LOCAL_MAX_SEQS}" \
    "$(_ferry_local_var "$n" APC_BLOCKS)" \
    "$(_ferry_local_var "$n" DRAFT_BLOCK)" \
    "$(_ferry_local_var "$n" CHECKPOINT_ENTRIES)" "$(_ferry_local_var "$n" CHECKPOINT_INTERVAL)" \
    "$(_ferry_local_var "$n" APC_MEMORY_GB)" \
    "$(_ferry_local_var "$n" BIN)" "$n" "$(_ferry_local_var "$n" GB)" "$LOCAL_GUARD_DIR" "$budget"
}

# _ferry_local_start_all: stack mode with extras. local-orch, then each extra
# model, all under the memory guard. The caller has validated the list.
_ferry_local_start_all() {
  local budget="" rc=0 n port
  budget=$(_ferry_local_ram_budget) || rc=$?
  (( rc == 0 )) || return 1
  _ferry_local_start_orch_guarded || return 1
  for n in $(_ferry_local_extra_names); do
    port="$(_ferry_local_var "$n" PORT)"
    _ferry_free_port "$port"
    _ferry_local_start_extra "$n" "$budget"
  done
}

# _ferry_local_wait_extras: wait (briefly) for each extra supervisor's status route.
_ferry_local_wait_extras() {
  local n
  for n in $(_ferry_local_extra_names); do
    _ferry_wait_http "http://127.0.0.1:$(_ferry_local_var "$n" PORT)/ferry/local" "local-$n (on demand)" 30 || true
  done
  return 0
}

# _ferry_local_stop_supervisor <port> <lane>: stop ferry's supervisor on <port>
# once nothing is in flight (bounded by FERRY_RELOAD_LOCAL_WAIT), as
# `ferry reload-local` does for local-orch. rc 0: stopped, or nothing was
# running; rc 1: busy, held by a stranger, or it would not stop (nothing killed
# in the first two cases).
_ferry_local_stop_supervisor() {
  local port="$1" lane="$2" holder="" rc=0 waited=0 bound="${FERRY_RELOAD_LOCAL_WAIT:-300}" st="" pid=""
  holder=$(_ferry_port_holder "$port" ferry-local-ondemand-marker) || rc=$?
  if (( rc == 1 )); then
    return 0
  elif (( rc == 2 )); then
    echo "Error: :$port ($lane) is held by something other than ferry's local supervisor ($holder); not touched."
    return 1
  fi
  echo ">>> [$lane] waiting (at most ${bound}s) until nothing is in flight..."
  while :; do
    st=$(curl -fsS -m 5 "http://127.0.0.1:$port/ferry/local" 2>/dev/null) || st=""
    [[ "$st" == *'"inflight": 0'* ]] && break
    if (( waited >= bound )); then
      echo "Error: $lane stayed busy for ${bound}s; not touched."
      return 1
    fi
    sleep 5
    waited=$(( waited + 5 ))
  done
  pid=$(lsof -t -nP -iTCP:"$port" -sTCP:LISTEN 2>/dev/null | head -1) || pid=""
  echo ">>> [$lane] stopping its supervisor (pid $pid); its server stops with it."
  kill -TERM "$pid" 2>/dev/null || true
  waited=0
  while kill -0 "$pid" 2>/dev/null && (( waited < 30 )); do
    sleep 1
    waited=$(( waited + 1 ))
  done
  if kill -0 "$pid" 2>/dev/null; then
    echo "Error: the $lane supervisor (pid $pid) did not stop within 30s."
    return 1
  fi
  return 0
}

# _ferry_local_reload_extras: `ferry reload-local` with extras configured.
# Restart each extra supervisor (or start one that is not running); a busy or
# foreign one is reported and left alone, and the rest still reload.
_ferry_local_reload_extras() {
  local budget="" rc=0 n port failed=0
  budget=$(_ferry_local_ram_budget) || rc=$?
  (( rc == 0 )) || return 1
  for n in $(_ferry_local_extra_names); do
    port="$(_ferry_local_var "$n" PORT)"
    if ! _ferry_local_stop_supervisor "$port" "local-$n"; then
      failed=1
      continue
    fi
    _ferry_local_start_extra "$n" "$budget"
    _ferry_wait_http "http://127.0.0.1:$port/ferry/local" "local-$n (on demand)" 30 || true
  done
  return $failed
}

# _ferry_local_probe <port>: "state, N in flight" from a supervisor's status
# route (a probe: it never loads a model), or "not running".
_ferry_local_probe() {
  local st="" state="" inflight=""
  st=$(curl -fsS -m 2 "http://127.0.0.1:$1/ferry/local" 2>/dev/null) || st=""
  if [[ -z "$st" ]]; then
    print -r -- "not running"
    return 0
  fi
  [[ "$st" =~ '"state": *"([a-z]+)"' ]] && state="$match[1]"
  [[ "$st" =~ '"inflight": *([0-9]+)' ]] && inflight="$match[1]"
  print -r -- "${state:-?}, ${inflight:-?} in flight"
}

# _ferry_local_yaml_stanza <lane> <model id> <port>: one route-config entry,
# the same shape as local-orch's in litellm-route-example.yaml.
_ferry_local_yaml_stanza() {
  print -r -- "  - model_name: $1"
  print -r -- "    litellm_params:"
  print -r -- "      model: openai/$2"
  print -r -- "      api_base: http://127.0.0.1:$3/v1"
  print -r -- '      api_key: "local"'
  print -r -- "      timeout: 1800"
  print -r -- "    model_info:"
  print -r -- "      public: true        # advertised in /v1/models"
  print -r -- "      id: $1-mlx"
}

# cmd_local_models [--yaml]: list the local models, or print their route-config
# stanzas. Reads only; never edits ~/.config/ferry/litellm.yaml.
cmd_local_models() {
  if (( CLIENT_MODE )); then
    echo "Error: Command 'ferry local-models' is only available on the LLM-Ferry Host Mac."
    exit 1
  fi
  local yaml=0 ok=1 n budget="" rc=0 src
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --yaml) yaml=1; shift ;;
      *) echo "ferry local-models: unknown option '$1' (see: ferry help local-models)" >&2; exit 2 ;;
    esac
  done
  _ferry_local_models_check || ok=0

  if (( yaml )); then
    if (( ! ok )); then
      echo "Fix the settings above first; no YAML printed." >&2
      exit 1
    fi
    print -r -- "# Paste under model_list: in ~/.config/ferry/litellm.yaml, then: ferry reload"
    print -r -- "# local-$LOCAL_ORCH_NAME is another name for the local-orch server."
    _ferry_local_yaml_stanza "local-$LOCAL_ORCH_NAME" "$LOCAL_MODEL_ORCH" "$LOCAL_ORCH_PORT"
    for n in $(_ferry_local_extra_names); do
      print -r -- ""
      _ferry_local_yaml_stanza "local-$n" "$(_ferry_local_var "$n" MODEL)" "$(_ferry_local_var "$n" PORT)"
    done
    return 0
  fi

  # The lane column is at least 16 wide and grows for a long LOCAL_ORCH_NAME.
  local w=16 fmt
  for n in "$LOCAL_ORCH_NAME" $(_ferry_local_extra_names); do
    (( ${#n} + 6 > w )) && w=$(( ${#n} + 6 ))
  done
  fmt="%-${w}s %-46s %-6s %-5s %s\n"
  printf "$fmt" LANE MODEL PORT GB STATE
  printf "$fmt" local-orch "$LOCAL_MODEL_ORCH" "$LOCAL_ORCH_PORT" "$LOCAL_ORCH_GB" "$(_ferry_local_probe "$LOCAL_ORCH_PORT")"
  printf "$fmt" local-sub "(same server as local-orch)" "" "" ""
  printf "$fmt" "local-$LOCAL_ORCH_NAME" "(same server as local-orch)" "" "" ""
  for n in $(_ferry_local_extra_names); do
    printf "$fmt" "local-$n" "$(_ferry_local_var "$n" MODEL)" "$(_ferry_local_var "$n" PORT)" \
      "$(_ferry_local_var "$n" GB)" "$(_ferry_local_probe "$(_ferry_local_var "$n" PORT)")"
  done
  budget=$(_ferry_local_ram_budget 2>/dev/null) || rc=$?
  src="LOCAL_RAM_BUDGET_GB"
  [[ -z "$LOCAL_RAM_BUDGET_GB" ]] && src="60% of RAM; LOCAL_RAM_BUDGET_GB overrides it"
  if (( rc )); then
    echo "Budget: unknown (set LOCAL_RAM_BUDGET_GB)"
  else
    echo "Budget: $budget GB ($src)"
  fi
  if [[ -n "${LOCAL_EXTRA_MODELS:-}" ]]; then
    echo "Memory guard: on, shared through $LOCAL_GUARD_DIR"
    echo "One local model is loaded at a time: a request to another unloads the idle one first."
  else
    echo "Memory guard: off (no LOCAL_EXTRA_MODELS)"
  fi
  echo "Route config stanzas: ferry local-models --yaml"
  (( ok )) || exit 1
  return 0
}

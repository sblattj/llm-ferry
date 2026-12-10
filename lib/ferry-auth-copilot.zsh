# ferry auth-copilot: sign-in for the GitHub Copilot provider (github_copilot/*
# lanes). Not to be confused with `ferry copilot` (lib/ferry-copilot.zsh), which
# points the Copilot CLI at ferry; this is the other direction, ferry calling
# Copilot's models on a Copilot subscription.
#
# The engine is front/ferry_copilot_auth.py (stdlib only, so any python3 runs
# it). It owns every token: the GitHub OAuth token from the device-code sign-in
# and the short-lived Copilot token it exchanges for, both 0600 under
# $FERRY_COPILOT_DIR (default ~/.config/ferry/copilot). The front's litellm
# hook (install_copilot_auth_hook in front/ferry_front.py) reads the same dir,
# so a sign-in here is live on the next request with no restart.
#
# Nothing on this side reads a token: every line printed comes from the
# engine's status output, which carries only login, expiry and paths.

# The engine script. Empty = resolve from $APP_DIR at call time.
FERRY_COPILOT_AUTH_PY="${FERRY_COPILOT_AUTH_PY:-}"

_ferry_copilot_auth_script() {
  if [[ -n "$FERRY_COPILOT_AUTH_PY" ]]; then
    print -r -- "$FERRY_COPILOT_AUTH_PY"
    return 0
  fi
  local d="$APP_DIR"
  [[ -f "$d/front/ferry_copilot_auth.py" ]] || d="${d:h}"
  print -r -- "$d/front/ferry_copilot_auth.py"
}

_ferry_auth_copilot_usage() {
  cat <<'EOF'
ferry auth-copilot: GitHub Copilot subscription sign-in for github_copilot/* lanes.

Usage:
  ferry auth-copilot login           GitHub device-code sign-in in this terminal
                                     (open the URL, type the code). Stores the
                                     tokens 0600 under ~/.config/ferry/copilot.
  ferry auth-copilot import          Reuse a sign-in another Copilot client already
                                     saved on this machine (VS Code / JetBrains
                                     apps.json or hosts.json, litellm, copilot-api).
  ferry auth-copilot status [--json] Signed-in account, Copilot token expiry, plan.
                                     Exits 2 when signed out. Never prints tokens.
  ferry auth-copilot refresh         Exchange for a fresh Copilot token now.
  ferry auth-copilot models [--json] [--all]
                                     Models this subscription can call, as lane
                                     model names (github_copilot/<id>).
  ferry auth-copilot logout          Delete the stored tokens.

The token dir is ~/.config/ferry/copilot; redirect it with FERRY_COPILOT_DIR.
Lanes use it as model: github_copilot/<id> (see litellm-route-example.yaml).
`ferry copilot` is a different command: it points the Copilot CLI at ferry.
EOF
}

cmd_auth_copilot() {
  local sub="${1:-}"
  case "$sub" in
    --help|-h|help) _ferry_auth_copilot_usage; return 0 ;;
    "") _ferry_auth_copilot_usage; return 1 ;;
    login|import|status|refresh|models|logout) ;;
    *)
      echo "Unknown subcommand for 'ferry auth-copilot': $sub" >&2
      echo "Run: ferry auth-copilot --help" >&2
      exit 1
      ;;
  esac
  local script
  script="$(_ferry_copilot_auth_script)"
  if [[ ! -f "$script" ]]; then
    echo "Error: Copilot auth engine missing: $script" >&2
    echo "Is ferry installed here? Run: ferry install" >&2
    exit 1
  fi
  # The engine inherits the terminal (login prints the device code there).
  # errexit-safe: keep its exit code (2 = signed out) for the caller.
  local rc=0
  python3 "$script" "$@" || rc=$?
  return $rc
}

# _ferry_copilot_status_line: one line for `ferry status`, printed only when
# this host uses the Copilot provider (a token dir exists, or an uncommented
# `model:` line in the route config names a github_copilot/ model; the
# commented example lanes in litellm-route-example.yaml do not count).
# Prints nothing otherwise, so hosts without
# Copilot see byte-identical status output.
_ferry_copilot_status_line() {
  local cfg="${1:-}" dir="${FERRY_COPILOT_DIR:-$HOME/.config/ferry/copilot}"
  local used=0
  [[ -f "$dir/github-token" ]] && used=1
  if (( ! used )) && [[ -n "$cfg" && -f "$cfg" ]] && grep -qE '^[[:space:]]*model:[[:space:]]*["'"'"']?github_copilot/' "$cfg" 2>/dev/null; then
    used=1
  fi
  (( used )) || return 0
  local script line
  script="$(_ferry_copilot_auth_script)"
  [[ -f "$script" ]] || return 0
  line="$(python3 "$script" status 2>/dev/null)" || true
  [[ -n "$line" ]] || line="state unknown"
  echo "  Copilot:     $line"
}

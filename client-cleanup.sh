#!/bin/zsh
# client-cleanup.sh — remove every trace of llm-ferry from a CLIENT laptop.
# The inverse of client-bootstrap.sh: uninstall the ferry CLI, delete the
# client profile and ferry-written opencode + claude + cline configs, strip
# the shell wrappers (opencode, claude and codex) and the host-code alias from
# ~/.zshrc, unwire the ferry provider from Prime Agent's models.json, and
# remove the guardrail files bootstrap installed.
#
#   curl -fsSL http://<host>:<share-port>/client-cleanup.sh | zsh
#   curl -fsSL http://<host>:<share-port>/client-cleanup.sh | zsh -s -- --full
#   curl -fsSL http://<host>:<share-port>/client-cleanup.sh | zsh -s -- --dry-run
#
# Two scopes:
#   default   removes ferry itself. Opencode's own session database
#             (~/.local/share/opencode) is REPORTED but kept — that is your
#             actual chat history, not ferry's.
#   --full    additionally deletes the opencode session DB. Irreversible.
#             The script refuses --full without --yes so a fat-fingered
#             `curl | zsh -s -- --full` cannot wipe history on its own.
#
# --dry-run prints every action without touching anything. Run it first.
#
# Scope-agnostic on purpose: it removes whatever is actually there, so it undoes
# a default bootstrap, a `--profiles-only` one, and a `--no-opencode` one without
# being told which. Anything a narrow bootstrap never created is reported as
# "not present" rather than treated as an error.

set -eu

DRY_RUN=0
FULL=0
YES=0
for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --full)    FULL=1 ;;
    --yes)     YES=1 ;;
    *) echo "Unknown flag: $arg (want: --dry-run, --full, --yes)"; exit 1 ;;
  esac
done

if [[ $FULL -eq 1 && $YES -eq 0 ]]; then
  echo "Refusing --full without --yes."
  echo "  --full deletes ~/.local/share/opencode (your session history) and"
  echo "  cannot be undone. Re-run with:  --full --yes"
  exit 1
fi

# run/do: under --dry-run, print instead of execute. Deliberately NOT a plain
# `eval` wrapper — the arguments are all literals from this script.
run() {
  if [[ $DRY_RUN -eq 1 ]]; then
    echo "    [dry-run] $*"
  else
    "$@"
  fi
}

echo "================================================================="
echo "                  LLM-FERRY CLIENT CLEANUP"
[[ $DRY_RUN -eq 1 ]] && echo "                     (DRY RUN — nothing changes)"
[[ $FULL    -eq 1 ]] && echo "              (FULL — includes opencode session DB)"
echo "================================================================="

# --- 1. Report the opencode session store ----------------------------------
# It exists whether or not ferry was ever installed (a bare opencode makes it),
# so it is inventory, not an action, unless --full was given.
OC_DATA="$HOME/.local/share/opencode"
if [[ -d "$OC_DATA" ]]; then
  oc_size=$(du -sh "$OC_DATA" 2>/dev/null | awk '{print $1}')
  echo ">>> opencode data store: $OC_DATA ($oc_size)"
  if [[ $FULL -eq 1 ]]; then
    echo "    --full given: DELETING session history."
    run rm -rf "$OC_DATA"
  else
    echo "    Keeping it (default scope). Re-run with --full --yes to delete."
  fi
else
  echo ">>> opencode data store: not present"
fi
echo ""

# --- 1c. Unwire the agentic coding CLIs (issue #3) ---------------------------
# Runs BEFORE the ferry CLI goes (section 2) and before ~/.config/ferry goes
# (section 3): every `ferry <client>` left a record in ~/.config/ferry/
# <client>.json naming the files it created (with their sha256) and the one
# member it added to each config it edited. `ferry <client> --unwire` undoes
# exactly that: a created file the user changed since is kept, an edited file
# only loses ferry's own entry, the user's config and login are never touched.
# No CLI left to ask (a half-removed install)? The same record-driven removal
# of created files runs inline, and edited files are listed for a hand fix.
echo ">>> Unwiring the agentic coding CLIs (ferry agents)..."
AGENT_DRY=(); [[ $DRY_RUN -eq 1 ]] && AGENT_DRY=(--dry-run)
if [[ -x "$HOME/.local/bin/ferry" ]]; then
  agent_list=(${(f)"$(env -u OPENCODE_CONFIG "$HOME/.local/bin/ferry" agents --list 2>/dev/null)"})
  for _ac in "${agent_list[@]}"; do
    [[ -n "$_ac" && -f "$HOME/.config/ferry/$_ac.json" ]] || continue
    env -u OPENCODE_CONFIG "$HOME/.local/bin/ferry" "$_ac" --unwire "${AGENT_DRY[@]}" \
      || echo "    WARNING: 'ferry $_ac --unwire' failed; see above."
  done
else
  python3 - "$HOME/.config/ferry" "$DRY_RUN" <<'PYEOF' || true
import glob, hashlib, json, os, sys
cfg, dry = sys.argv[1], sys.argv[2] == "1"
for rec_path in sorted(glob.glob(os.path.join(cfg, "*.json"))):
    try:
        rec = json.load(open(rec_path))
    except Exception:
        continue
    if not isinstance(rec, dict) or "created" not in rec or "client" not in rec:
        continue
    for c in rec.get("created", []):
        p = c.get("path", "")
        if not os.path.isfile(p):
            continue
        with open(p, "rb") as f:
            same = hashlib.sha256(f.read()).hexdigest() == c.get("sha256")
        if not same:
            print(f"    Kept {p}: changed since ferry wrote it.")
        elif dry:
            print(f"    [dry-run] would remove {p}")
        else:
            os.remove(p)
            print(f"    Removed {p}")
    for e in rec.get("edited", []):
        print(f"    By hand: remove ferry's entry {e.get('keys') or e.get('kind')} "
              f"from {e.get('path')} (no ferry CLI left to do it).")
PYEOF
fi
echo ""

# --- 1d. Remove the localhost forwarder (issue #14, macOS) ------------------
# `ferry forwarder install` left a per-user LaunchAgent. Stop it and remove its
# plist; the relay script lives in ~/.config/ferry and goes with section 3.
# Inline rather than `ferry forwarder uninstall`, so a half-removed install
# (no CLI left) still comes out clean.
if [[ "$(uname -s)" == "Darwin" ]]; then
  FWD_PLIST="${FERRY_LAUNCHAGENTS_DIR:-$HOME/Library/LaunchAgents}/com.llm-ferry.forwarder.plist"
  echo ">>> Removing the localhost forwarder (launchd job com.llm-ferry.forwarder)..."
  # bootout even with no plist: a job still loaded after its plist was deleted
  # keeps relaying until logout. Harmless when nothing is loaded.
  if [[ $DRY_RUN -eq 1 ]]; then
    echo "    [dry-run] ${FERRY_LAUNCHCTL:-launchctl} bootout gui/$(id -u)/com.llm-ferry.forwarder"
  else
    "${FERRY_LAUNCHCTL:-launchctl}" bootout "gui/$(id -u)/com.llm-ferry.forwarder" >/dev/null 2>&1 || true
  fi
  if [[ -f "$FWD_PLIST" ]]; then
    run rm -f "$FWD_PLIST"
    echo "    Removed $FWD_PLIST"
  else
    echo "    Not present, skipping."
  fi
  echo ""
fi

# --- 2. Remove the ferry CLI ------------------------------------------------
FERRY_BIN="$HOME/.local/bin/ferry"
echo ">>> Removing the 'ferry' CLI..."
if [[ -f "$FERRY_BIN" ]]; then
  run rm -f "$FERRY_BIN"
  echo "    Removed $FERRY_BIN"
else
  echo "    Not installed ($FERRY_BIN missing) — skipping."
fi
echo ""

# --- 2b. Capture the Cline record BEFORE ~/.config/ferry goes ----------------
# Section 3 deletes ~/.config/ferry wholesale, which takes ferry's own cline
# record (~/.config/ferry/cline.json) with it — but the Cline unwire in
# section 5b needs the host/port/key `ferry cline` wrote WITH, to prove a
# base URL or API key is ferry's before taking it out. Both records are read
# here, cline.json first (it is what `ferry cline` actually recorded);
# client.json is the fallback for host/port and for the key cline.json
# omits when it is "local" (v1.39.0 device keys are stored as api_key in
# either file; both spellings are read). When neither file exists (never
# opted in, or a half-cleaned machine) everything stays empty and section 5b
# stays best-effort: only the "local" key spelling remains provable.
CLINE_HOST=""; CLINE_PORT=""; CLINE_KEY=""
cline_rec=$(python3 - "$HOME/.config/ferry/cline.json" "$HOME/.config/ferry/client.json" <<'PYEOF'
import json, sys
rec = {}
for p in sys.argv[1:]:          # first record that carries a key wins
    try:
        with open(p) as f:
            d = json.load(f)
    except Exception:
        continue
    if not isinstance(d, dict):
        continue
    for k in ("host", "port", "api_key", "master_key"):
        if k not in rec and d.get(k) is not None:
            rec[k] = str(d.get(k))
key = rec.get("api_key") or rec.get("master_key") or ""
print(f"{rec.get('host','')}\t{rec.get('port','')}\t{key}")
PYEOF
)
CLINE_HOST="${cline_rec%%$'\t'*}"; cline_rest="${cline_rec#*$'\t'}"
CLINE_PORT="${cline_rest%%$'\t'*}"
CLINE_KEY="${cline_rest#*$'\t'}"

# --- 2c. Capture the Prime Agent record BEFORE ~/.config/ferry goes ----------
# Same reason as 2b: the Prime unwire in section 5c must know which models.json
# `ferry prime` wrote (agent_dir / models_path) and the host:port that proves
# the provider is ferry's, and ~/.config/ferry/prime.json is deleted in
# section 3. prime.json first, client.json as the fallback for host/port/key.
# Fields come back tab-separated; absent stays empty (best-effort then).
PRIME_HOST=""; PRIME_PORT=""; PRIME_MODELS=""
prime_rec=$(python3 - "$HOME/.config/ferry/prime.json" "$HOME/.config/ferry/client.json" <<'PYEOF'
import json, sys
rec = {}
for p in sys.argv[1:]:
    try:
        with open(p) as f:
            d = json.load(f)
    except Exception:
        continue
    if not isinstance(d, dict):
        continue
    for k in ("host", "port", "models_path"):
        if k not in rec and d.get(k) is not None:
            rec[k] = str(d.get(k))
print(f"{rec.get('host','')}\t{rec.get('port','')}\t{rec.get('models_path','')}")
PYEOF
)
PRIME_HOST="${prime_rec%%$'\t'*}"; prime_rest="${prime_rec#*$'\t'}"
PRIME_PORT="${prime_rest%%$'\t'*}"
PRIME_MODELS="${prime_rest#*$'\t'}"

# --- 3. Remove the client profile + ferry-written opencode profiles ---------
# The whole directory goes, which also takes the claude profile
# (~/.config/ferry/claude.json), the cline/codex/prime records
# (~/.config/ferry/{cline,codex,prime}.json) and the client.json
# "claude_mode"/"cline_mode"/"codex_mode"/"prime_mode" keys with it — there is
# no scenario where client.json survives this script. Sections 2b/2c already
# read out what the cline and prime unwires need; nothing else looks back.
echo ">>> Removing ~/.config/ferry (client profile, opencode lane profiles,"
echo "    claude + cline + codex + prime records, last-lane marker, takeover snapshots)..."
if [[ -d "$HOME/.config/ferry" ]]; then
  run rm -rf "$HOME/.config/ferry"
  echo "    Removed ~/.config/ferry"
else
  echo "    Not present — skipping."
fi
echo ""

# --- The surgical unwiring both opencode config files share -----------------
# `ferry opencode` writes FOUR things a cleanup has to take back out:
#   1. provider.ferry in opencode.json (the takeover proper);
#   2. the goal-plugin spec in the `plugin` array of opencode.json AND of
#      tui.json (v1.30.1 mirrors it: opencode reads TUI-half plugins from
#      tui.json only);
#   3. a top-level `command.goal` in opencode.json, the plugin's /goal command;
#   4. since v1.30.3, ferry's OWN copy of the installed package, kept at
#      ${XDG_DATA_HOME:-$HOME/.local/share}/ferry/opencode-goal-plugin — the
#      directory tui.json now points at. Section 4c removes it.
# One function does one file, so sections 4 and 4b cannot drift apart. Anything
# else in either file is left exactly as it was, and the original is snapshotted
# to <name>.<UTC>.jsonc before the first write — the same convention `ferry
# opencode` uses, one snapshot per file per run.
#
# The plugin matching rules MIRROR is_goal_spec()/is_path_entry() in
# lib/ferry-integrate.zsh: every REMOTE spelling ferry ever wrote is ours to
# remove (bare npm name, the scoped upstream name, github:owner/repo with or
# without a #ref, git+https, an archive/refs/tags tarball URL, and the
# ["spec", {opts}] tuple form), while a LOCAL FILESYSTEM PATH never is —
# opencode accepts a path and Bun cannot resolve a private repo over `github:`,
# so a hard fork of this plugin can only be named that way, and it is the
# user's entry, not ferry's.
#
# ONE path is the exception, and it is ferry's own (v1.30.3): opencode cannot
# load the TUI half out of its own package cache, because that cache directory
# carries the spec verbatim in its name and Bun's plugin runner splits a module
# path at the first colon into namespace:path — so the bundle's bare `solid-js`
# import is never rewritten and the load dies with "Cannot find package
# 'solid-js'". ferry therefore keeps a colon-free COPY of the package it owns
# and writes THAT into tui.json as a file:// URL. is_managed_tui_entry() below
# recognises it by LOCATION and runs ahead of the local-path exclusion; every
# other path entry still belongs to the user.
unwire_goal_plugin() {   # <config path> <opencode|tui>
  python3 - "$1" "$2" <<'PYEOF'
import json, sys, shutil, datetime, os, urllib.parse

path, mode = sys.argv[1], sys.argv[2]

# --- Mirrored from lib/ferry-integrate.zsh (GOAL_* constants, is_path_entry,
# is_goal_spec, GOAL_COMMAND). Duplicated on purpose: this script is fetched
# and piped straight into zsh, so it cannot import anything.
# The plugin moved: through v0.11.0 it was sblattj/OpenCode-goal-plugin (npm name
# opencode-goal-plugin, repo now gone); since then it is
# sblattj/opencode-goal-pro-max-complete-plugin. Both are ferry's to remove.
GOAL_NAME_MATCHES = {
    "opencode-goal-pro-max-complete-plugin",
    "github:sblattj/opencode-goal-pro-max-complete-plugin",
    "opencode-goal-plugin",
    "@prevalentware/opencode-goal-plugin",
    "willytop8/opencode-goal-plugin",
    "github:willytop8/opencode-goal-plugin",
    "sblattj/opencode-goal-plugin",
    "github:sblattj/opencode-goal-plugin",
}
GOAL_REPO_MARKERS = ("sblattj/opencode-goal-pro-max-complete-plugin",
                     "sblattj/opencode-goal-plugin",
                     "willytop8/opencode-goal-plugin")
GOAL_COMMAND = {
    "description": "Set a session-scoped goal and auto-continue until complete.",
    "template": "$ARGUMENTS",
    "agent": "build",
}
# The ownership stamp ferry drops inside its managed copy ("<spec>\n<ref>\n<pkg>\n"):
# its PRESENCE is what separates our directory from one a user happened to put at
# that path. Section 4c does the actual check in shell, so nothing below reads
# this — it is declared here, under the name lib/ferry-integrate.zsh uses, so the
# two halves of ferry cannot end up stamping and looking for different files.
GOAL_TUI_MARKER = ".ferry-goal-plugin"


def raw_spec(entry):
    """The spec string of a plugin entry ("spec" or ["spec", {opts}])."""
    return entry[0] if isinstance(entry, list) and entry else entry


def goal_tui_dir():
    """Where ferry keeps its own colon-free copy of the goal plugin.

    Kept byte-identical to the shell computation in section 4c
    (${XDG_DATA_HOME:-$HOME/.local/share}/ferry/opencode-goal-plugin) and to
    lib/ferry-integrate.zsh, so the entry we match and the directory we delete
    can never be two different places.
    """
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share")
    return os.path.abspath(os.path.join(base, "ferry", "opencode-goal-plugin"))


def is_managed_tui_entry(entry):
    """Is this entry ferry's OWN managed copy rather than a user's fork?

    It arrives as the file:// URL pathlib's as_uri() produces (percent-encoded
    when the path has spaces), and could be hand-edited into a plain or `~`
    path, so all three are normalised before the comparison. Symlinks are NOT
    resolved: `ferry opencode` builds the entry from the same $HOME string this
    runs under, and realpath() on one side only would make them differ.
    """
    raw = raw_spec(entry)
    if not isinstance(raw, str):
        return False
    low = raw.lower()
    if low.startswith("file://"):
        raw = urllib.parse.unquote(raw[len("file://"):])
    elif low.startswith("file:"):
        raw = urllib.parse.unquote(raw[len("file:"):])
    elif not raw.startswith(("/", ".", "~")):
        return False
    raw = os.path.abspath(os.path.normpath(os.path.expanduser(raw)))
    return raw == goal_tui_dir()


def pkg_name(entry):
    """The npm NAME half of a plugin entry (the raw string when it has none)."""
    entry = raw_spec(entry)
    if not isinstance(entry, str):
        return None
    if "#" in entry:
        entry = entry.rsplit("#", 1)[0]
    # Split at the FIRST separating "@": the canonical spec is
    # `opencode-goal-pro-max-complete-plugin@https://...`, and a URL may carry an "@" of its own.
    # A leading "@" is an npm SCOPE, not a separator.
    if entry.startswith("@"):
        rest = entry[1:]
        return "@" + rest.split("@", 1)[0] if "@" in rest else entry
    if "@" in entry:
        return entry.split("@", 1)[0]
    return entry


def is_path_entry(entry):
    """A local filesystem path (or file:// URL): somebody's fork, never ours."""
    raw = raw_spec(entry)
    if not isinstance(raw, str):
        return False
    return raw.startswith(("/", ".", "~")) or raw.lower().startswith("file:")


def is_goal_spec(entry):
    """Any spelling of ferry's goal plugin that is ferry's to remove.

    Every REMOTE spelling, plus the one LOCAL path ferry itself writes — its
    managed copy. Ordering matters: the managed check has to run BEFORE the
    local-path exclusion, or the file:// URL v1.30.3 puts in tui.json reads as
    somebody's fork and is left behind forever.
    """
    raw = raw_spec(entry)
    if not isinstance(raw, str):
        return False
    if is_managed_tui_entry(raw):
        return True
    if is_path_entry(raw):
        return False
    name = pkg_name(raw)
    if isinstance(name, str) and name.lower() in GOAL_NAME_MATCHES:
        return True
    low = raw.lower()
    return any(m in low for m in GOAL_REPO_MARKERS)


try:
    with open(path) as f:
        cfg = json.load(f)
except Exception:
    print("    Could not parse as JSON — leaving it untouched.")
    sys.exit(0)
if not isinstance(cfg, dict):
    print("    Could not parse as JSON — leaving it untouched.")
    sys.exit(0)

# --- Decide everything BEFORE touching the file, so "nothing of ours is in
# here" stays a byte-for-byte no-op (a second cleanup run, a --profiles-only
# machine, somebody else's opencode setup).
# The provider fingerprint is the OBJECT KEY, never the apiKey: 'ferry opencode'
# writes provider.ferry and only provider.ferry, while the apiKey varies between
# 'local' and the front door's real master key (v1.22.0). Matching apiKey ==
# 'local' (the old fingerprint) missed every authed setup — and would have eaten
# a user's own unrelated provider that happens to use a 'local' token.
providers = cfg.get("provider") if mode == "opencode" else None
ferry_keys = ([name for name, p in providers.items()
               if isinstance(p, dict) and name == "ferry"]
              if isinstance(providers, dict) else [])

plugins = cfg.get("plugin")
kept_plugins, dead_plugins = [], []
if isinstance(plugins, list):
    for p in plugins:
        (dead_plugins if is_goal_spec(p) else kept_plugins).append(p)

# `command.goal` goes ONLY when it is still ferry's verbatim. `ferry opencode`
# merges it in and never overwrites an existing one, so anything else in there
# is the user's own command wearing our key.
commands = cfg.get("command") if mode == "opencode" else None
drop_goal_command = isinstance(commands, dict) and commands.get("goal") == GOAL_COMMAND

if not (ferry_keys or dead_plugins or drop_goal_command):
    print("    Nothing ferry-shaped found — file left unchanged.")
    sys.exit(0)

# tui.json exists ONLY because ferry mirrored the plugin into it. If the entry
# we are pulling out was all it held (its $schema is ours too — `ferry opencode`
# writes it when it creates the file), the file itself is the trace: delete it
# rather than leave an empty shell behind. No snapshot: there is nothing in it
# that was not ours.
if mode == "tui" and not kept_plugins and not (set(cfg) - {"$schema", "plugin"}):
    for e in dead_plugins:
        print(f"    Removed goal plugin entry {raw_spec(e)!r}")
    os.remove(path)
    print(f"    Removed {path} (it held nothing but ferry's plugin entry)")
    sys.exit(0)

# Snapshot before the FIRST write, same convention as `ferry opencode`
# (<name>.<UTC>.jsonc) — one per file per run, not one per change.
stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
snap = (path[: -len(".json")] if path.endswith(".json") else path) + f".{stamp}.jsonc"
shutil.copy2(path, snap)

for name in ferry_keys:
    del providers[name]
    print(f"    Removed ferry provider '{name}'")
# If ferry was the ONLY provider, the model/agent fields it wrote now point at
# nothing — drop them so a fresh `opencode` doesn't error on a dangling model.
if ferry_keys and not providers:
    for k in ("model", "small_model"):
        if k in cfg:
            del cfg[k]
            print(f"    Removed dangling '{k}' (no providers left)")

if dead_plugins:
    for e in dead_plugins:
        print(f"    Removed goal plugin entry {raw_spec(e)!r}")
    if kept_plugins:
        cfg["plugin"] = kept_plugins
    else:
        # An empty `plugin: []` is a leftover of ours, not a user setting.
        del cfg["plugin"]
        print("    Removed the now-empty 'plugin' list")

if drop_goal_command:
    del commands["goal"]
    print("    Removed the ferry /goal command")
    if not commands:
        del cfg["command"]
        print("    Removed the now-empty 'command' block")

with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
print(f"    Previous file kept beside it as .{stamp}.jsonc")
PYEOF
}

# grep_goal_plugin: does this file name ferry's goal plugin in a spelling that
# is ferry's to remove — any REMOTE one, or the managed copy? Used by --dry-run
# only, where there is no parsed config to inspect. The second grep is what
# keeps a local fork out of the report: a path entry's opening quote is followed
# by /, ., ~ or file:, and ferry writes these files with indent=2, so every
# array element sits on its own line. The third grep lets exactly one path back
# in. Being a text match rather than the python's exact path comparison, it can
# over-report a fork that happens to live under a directory called ferry/ — a
# dry run says "would", and the run itself still decides by location.
grep_goal_plugin() {
  if grep -iE '"[^"]*opencode-goal-(pro-max-complete-)?plugin' "$1" 2>/dev/null \
       | grep -qvE '"(/|\.|~|file:)'; then
    return 0
  fi
  # ...plus the single path entry that IS ours: ferry's managed copy, which
  # sits under <data dir>/ferry/ and reaches tui.json as a file:// URL. A
  # user's fork elsewhere on disk still fails both greps.
  grep -qiE '"(file:|/)[^"]*ferry/opencode-goal-plugin' "$1" 2>/dev/null
}

# --- 4. Unwire opencode's own default config --------------------------------
# Bootstrap ran `ferry opencode` against this file, which replaced the
# provider block with a baseURL pointing at the host, appended the goal plugin
# to `plugin`, and merged in `command.goal`. Removing the whole file would eat
# any non-ferry keys the user added since, so we strip only those three. If
# nothing ferry-shaped is found, the file is left exactly as-is.
OC_CFG="$HOME/.config/opencode/opencode.json"
echo ">>> Unwiring $OC_CFG ..."
if [[ -f "$OC_CFG" ]]; then
  if [[ $DRY_RUN -eq 1 ]]; then
    found=0
    if grep -q '"ferry": {' "$OC_CFG" 2>/dev/null; then
      echo "    [dry-run] would strip the ferry provider block from $OC_CFG"
      found=1
    fi
    if grep_goal_plugin "$OC_CFG"; then
      echo "    [dry-run] would remove the goal plugin entry from $OC_CFG"
      found=1
    fi
    if grep -q '"goal": {' "$OC_CFG" 2>/dev/null; then
      echo "    [dry-run] would remove the /goal command from $OC_CFG (only if still verbatim)"
      found=1
    fi
    [[ $found -eq 0 ]] && echo "    Nothing ferry-shaped found — file would be left alone."
  else
    unwire_goal_plugin "$OC_CFG" opencode
  fi
else
  echo "    Not present — skipping."
fi
echo ""

# --- 4b. Unwire opencode's tui.json (the plugin's TUI half) -----------------
# Since v1.30.1 `ferry opencode` MIRRORS the goal-plugin spec into
# ~/.config/opencode/tui.json, because opencode reads TUI-half plugins from
# tui.json/tui.jsonc alone — opencode.json's `plugin` array feeds the server
# loader only. Cleaning opencode.json and stopping there left the sidebar half
# still wired. Since v1.30.3 the entry mirrored here is no longer the npm spec
# but a file:// URL pointing at ferry's own copy of the package (section 4c
# removes the copy itself), so this is the one place a local path is ours.
# Path convention: $HOME/.config, spelled literally, exactly as
# every other path in this script; a machine that relocates its config with
# XDG_CONFIG_HOME is out of scope for the piped one-liner and should point the
# script at the real HOME instead.
TUI_CFG="$HOME/.config/opencode/tui.json"
echo ">>> Unwiring $TUI_CFG ..."
if [[ -f "$TUI_CFG" ]]; then
  if [[ $DRY_RUN -eq 1 ]]; then
    if grep_goal_plugin "$TUI_CFG"; then
      echo "    [dry-run] would remove the goal plugin entry from $TUI_CFG"
      echo "    [dry-run] would delete $TUI_CFG if that entry was all it held"
    else
      echo "    Nothing ferry-shaped found — file would be left alone."
    fi
  else
    unwire_goal_plugin "$TUI_CFG" tui
  fi
else
  echo "    Not present — skipping."
fi
echo ""

# --- 4c. Remove ferry's own copy of the goal plugin package -----------------
# v1.30.3 stopped pointing tui.json at opencode's package cache — that cache
# directory's name contains the spec verbatim, colons and all, and Bun's plugin
# runner splits a module path at the first colon, so the TUI half never loads
# from there. ferry keeps a colon-free copy instead, and owns it: the copy is
# stamped with a .ferry-goal-plugin marker naming the spec, ref and package it
# was made from. No marker, no removal — the path could be anything on a
# machine ferry never touched. XDG_DATA_HOME is honoured because the copy is
# INSTALLED against it, so ignoring it here would orphan the real directory
# while deleting a path that never existed.
GOAL_DATA_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/ferry"
GOAL_TUI_DIR="$GOAL_DATA_DIR/opencode-goal-plugin"
echo ">>> Removing ferry's own copy of the goal plugin ($GOAL_TUI_DIR)..."
if [[ -d "$GOAL_TUI_DIR" ]]; then
  if [[ -f "$GOAL_TUI_DIR/.ferry-goal-plugin" ]]; then
    run rm -rf "$GOAL_TUI_DIR"
    echo "    Removed $GOAL_TUI_DIR (ferry's TUI copy of the goal plugin)"
  else
    echo "    $GOAL_TUI_DIR exists but carries no ferry marker — left alone."
  fi
else
  echo "    Not present — skipping."
fi
# The parent goes only if we just emptied it — ~/.local/share/ferry is ferry's
# data root, and anything else living there is not this section's business.
if [[ -d "$GOAL_DATA_DIR" ]]; then
  run rmdir "$GOAL_DATA_DIR" 2>/dev/null || true
fi
echo ""

# --- ferry rc helper: the only code that rewrites a shell rc file -------------
# The same text is in lib/ferry-rcblock.zsh, client-bootstrap.sh and
# client-cleanup.sh: the two scripts are piped into zsh with no checkout to read
# from. lib/ferry-rcblock.test.py fails when the copies differ.
#
#   _ferry_rc_edit <rc> [--check] [--retire-master] [--pair START END]...
#                  [--drop PREFIX]... [--drop-line TEXT]... [--line PREFIX NEW]
#
# Stdin is the new block, markers included; empty stdin only removes. It is
# stdin because the block can hold a key, and argv is public. ALWAYS redirect
# stdin: under `curl | zsh` the inherited one is the script itself.
#   --pair   a block to replace or remove. The new block goes where the first
#            one was, or at the end of the file when there is none.
#   --drop   remove lines outside the blocks that start with PREFIX
#   --drop-line  the same for lines that are exactly TEXT
#   --line   replace lines that start with PREFIX by NEW
#   --check  only report damaged markers
#   --retire-master  a device key is in use now: blank the master keys that
#            older ferry versions wrote into these blocks, in every backup
#
# A damaged pair (a marker missing, twice, out of order, or another ferry marker
# inside) changes nothing and returns 3: ferry can't tell its own lines from the
# user's then. Otherwise the old file is saved next to <rc> (mode 0600) and the
# new one replaces it in one step, through a symlink and with the same mode. An
# unchanged result writes nothing.
_ferry_rc_edit() {
  python3 -c "$(cat <<'PYEOF'
import datetime, glob, os, re, stat, sys, tempfile

rc, args = sys.argv[1], sys.argv[2:]
check, retire, pairs, drops, exact, subs = False, False, [], [], [], []
while args:
    a = args.pop(0)
    if a == "--check":
        check = True
    elif a == "--retire-master":
        retire = True
    elif a == "--pair":
        pairs.append((args.pop(0), args.pop(0)))
    elif a == "--drop":
        drops.append(args.pop(0))
    elif a == "--drop-line":
        exact.append(args.pop(0))
    elif a == "--line":
        subs.append((args.pop(0), args.pop(0)))
    else:
        sys.exit("_ferry_rc_edit: unknown option " + a)

ENC = dict(encoding="utf-8", errors="surrogateescape", newline="")

def read(p):
    with open(p, **ENC) as f:
        return f.read()

def put(fd, text):
    with os.fdopen(fd, "w", **ENC) as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())

def fail(msg, code=1):
    print("    ERROR: " + msg, file=sys.stderr)
    sys.exit(code)

block = "" if check else sys.stdin.buffer.read().decode("utf-8", "surrogateescape")
real = os.path.realpath(rc)
try:
    exists = os.path.exists(real)
    old = read(real) if exists else ""
except OSError as e:
    fail(f"could not read {rc}: {e.strerror}. Nothing was changed.")
lines = re.findall(r"[^\n]*\n|[^\n]+", old)
bare = [l.strip() for l in lines]
any_marker = re.compile(r"# (>>> ferry .+ >>>|<<< ferry .+ <<<)$")

def at(idx):
    return ", ".join(str(i + 1) for i in idx)

spans, problems = [], []
for start, end in pairs:
    s = [i for i, l in enumerate(bare) if l == start]
    e = [i for i, l in enumerate(bare) if l == end]
    if not s and not e:
        continue
    if not e:
        problems.append(f"line {at(s)} is '{start}', but its end marker '{end}' is missing")
    elif not s:
        problems.append(f"line {at(e)} is '{end}', but its start marker '{start}' is missing")
    elif len(s) > 1 or len(e) > 1:
        problems.append(f"'{start}' is on line {at(s)} and '{end}' on line {at(e)}; "
                        "each may be there only once")
    elif e[0] < s[0]:
        problems.append(f"the end marker '{end}' (line {at(e)}) is above its start "
                        f"marker '{start}' (line {at(s)})")
    else:
        inside = [i for i in range(s[0] + 1, e[0]) if any_marker.match(bare[i])]
        if inside:
            problems.append(f"the block '{start}' (lines {s[0] + 1} to {e[0] + 1}) has another "
                            f"ferry marker inside, on line {at(inside)}")
        else:
            spans.append((s[0], e[0]))
if problems:
    fail(f"the ferry markers in {rc} are damaged, so ferry left the file as it is:\n"
         + "".join(f"      - {p}\n" for p in problems)
         + "    To fix: in that file, delete the marker lines named above and the lines ferry\n"
           "    wrote with them, keep your own lines, then run the same command again.", 3)
if check:
    sys.exit(0)

in_block = {i for s, e in spans for i in range(s, e + 1)}
first = min((s for s, _ in spans), default=None)
if block and not block.endswith("\n"):
    block += "\n"
out, removed = [], 0
for i, l in enumerate(lines):
    if i == first and block:
        out.append(block)
    if i in in_block or bare[i] in exact or any(l.lstrip().startswith(d) for d in drops):
        removed += 1
        continue
    for prefix, text in subs:
        if l.startswith(prefix):
            l = text + "\n"
    out.append(l)
if (block and first is None) or (removed and not block):
    while out and not out[-1].strip():
        out.pop()
if block and first is None:
    if out:
        if not out[-1].endswith("\n"):
            out[-1] += "\n"
        out.append("\n")
    out.append(block)
new = "".join(out)

# Up to v1.56.3 the blocks held the key itself. A device key (fk-) retires a
# master key, so the master is blanked in the backups too: the rule claude.json's
# backups already follow. The backups are read as well as the file: the block
# that held the master may have been replaced in an earlier run. Today's blocks
# have a double-quoted variable there, which KEY does not match.
KEY = r"(ANTHROPIC_AUTH_TOKEN|FERRY_CODEX_KEY)=('?)([^\s'\"]+)\2"
retired, backups = set(), {}
if retire:
    for p in glob.glob(glob.escape(rc) + ".ferry.*.bak"):
        try:
            backups[p] = read(p)
        except OSError as e:
            print(f"    WARNING: could not check {p} for an old key: {e.strerror}", file=sys.stderr)
    for text in [old, *backups.values()]:
        for start, end in pairs:
            for was in re.findall(re.escape(start) + r"\n.*?" + re.escape(end), text, re.S):
                retired |= {m[2] for m in re.findall(KEY, was)
                            if m[2] != "local" and not m[2].lower().startswith("fk-")}

def redact(text):
    return re.sub(KEY, lambda m: m[1] + "='<redacted: replaced by ferry device key>'"
                  if m[3] in retired else m[0], text)

if new != old:
    tmp = None
    try:
        if exists and not os.access(real, os.W_OK):
            fail(f"{rc} is read-only. Nothing was changed.")
        if exists:
            stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
            # Next to <rc>, not next to a symlink's target: that is often a git
            # repo of dotfiles, and the backup can hold a key.
            bak = f"{rc}.ferry.{stamp}.bak"
            put(os.open(bak, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), redact(old))
        fd, tmp = tempfile.mkstemp(prefix=".ferry-rc.", dir=os.path.dirname(real))
        put(fd, new)
        if exists:
            mode = stat.S_IMODE(os.stat(real).st_mode)
        else:
            mask = os.umask(0)
            os.umask(mask)
            mode = 0o666 & ~mask
        os.chmod(tmp, mode)
        os.replace(tmp, real)
        tmp = None
    except OSError as e:
        fail(f"could not rewrite {rc}: {e.strerror}.")
    finally:
        if tmp and os.path.exists(tmp):
            os.unlink(tmp)
    if exists:
        print(f"    Backup of the old {rc}: {bak}")
for p, text in backups.items():
    if redact(text) != text:
        try:
            put(os.open(p, os.O_WRONLY | os.O_TRUNC), redact(text))
        except OSError as e:
            fail(f"could not blank the old master key in {p}: {e.strerror}.")
if not block and not subs:
    print(f"    Removed {removed} ferry line(s) from {rc}")
PYEOF
)" "$@"
}
# --- end ferry rc helper ---

# --- 5. Strip the shell wrappers + host-code alias from ~/.zshrc ------------
# Reuses bootstrap's own markers for the wrapper block(s) — the opencode one,
# the claude one `ferry claude` installs and the codex one `ferry codex`
# installs (# >>> ferry codex profiles >>>; ~/.codex is never touched) — plus the host-code alias, its
# comment banner, and the legacy `alias opencode*=` / `alias claude-ferry*=`
# lines from older hand-wired setups. Damaged markers leave the whole file alone;
# the rest of the cleanup goes on and the exit code says so.
ZSHRC="$HOME/.zshrc"
RC_DAMAGED=0
RC_PAIRS=(
  --pair "# >>> ferry opencode profiles >>>" "# <<< ferry opencode profiles <<<"
  --pair "# >>> ferry claude profiles >>>" "# <<< ferry claude profiles <<<"
  --pair "# >>> ferry codex profiles >>>" "# <<< ferry codex profiles <<<"
)
echo ">>> Stripping ferry wrappers from ~/.zshrc..."
if [[ -f "$ZSHRC" ]]; then
  if [[ $DRY_RUN -eq 1 ]]; then
    hits=$(grep -cE 'ferry opencode profiles|ferry claude profiles|ferry codex profiles|alias host-code=|# LLM-Ferry Shortcut|alias claude-ferry' "$ZSHRC" 2>/dev/null || true)
    echo "    [dry-run] $hits ferry line(s)/marker(s) found in ~/.zshrc"
    _ferry_rc_edit "$ZSHRC" --check "${RC_PAIRS[@]}" </dev/null || RC_DAMAGED=1
  else
    _ferry_rc_edit "$ZSHRC" "${RC_PAIRS[@]}" \
      --drop "alias host-code=" --drop-line "# LLM-Ferry Shortcut" \
      --drop "alias opencode-cloud=" --drop "alias opencode-local=" --drop "alias opencode=" \
      --drop "alias claude-ferry=" --drop "alias claude-ferry-local=" \
      </dev/null || RC_DAMAGED=1
  fi
else
  echo "    No ~/.zshrc — skipping."
fi
echo ""

# --- 5b. Unwire Cline (VS Code) ----------------------------------------------
# `ferry cline` writes three provider files under ~/.cline —
# data/globalState.json, data/secrets.json and data/settings/providers.json —
# and keeps a <file>.<UTC>.ferry.bak snapshot beside each before the first
# modify per run. NEVER rm -rf ~/.cline: the user's chat history and
# checkpoints live there and are not ferry's to delete. Per file:
#   - snapshots present -> restore the NEWEST one's content into the live
#     file and delete every snapshot: the recorded pre-ferry state beats any
#     strip we could compute, and the restore makes the newest one redundant.
#   - no snapshots      -> strip only the keys ferry wrote, and only while
#     they still prove out as ferry's (the guards in the python below): the
#     base URL must still point at the host:port captured in section 2b, the
#     API key must equal the recorded master_key or "local", and
#     lastUsedProvider goes only while it still names openai-compatible.
CLINE_DATA="${CLINE_DATA_DIR:-${CLINE_DIR:-$HOME/.cline}/data}"
# The base the guards compare against; empty when section 2b found no record
# at all, which is the "cannot prove ownership" case, not a URL of ":".
CLINE_BASE=""
[[ -n "$CLINE_HOST" && -n "$CLINE_PORT" ]] && CLINE_BASE="$CLINE_HOST:$CLINE_PORT"
unwire_cline_file() {   # <path> <globalstate|secrets|providers> <host:port> <key>
  python3 - "$1" "$2" "$3" "$4" <<'PYEOF'
import json, sys

path, kind, base, key = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
ferry_url = f"http://{base}/v1" if base else ""

try:
    with open(path) as f:
        cfg = json.load(f)
except Exception:
    print("    Could not parse as JSON — leaving it untouched.")
    sys.exit(0)
if not isinstance(cfg, dict):
    print("    Could not parse as JSON — leaving it untouched.")
    sys.exit(0)

# Decide everything BEFORE touching the file (same rule as the opencode
# unwire above): nothing provably ferry's means a byte-for-byte no-op.
removed, note = [], ""
if kind == "globalstate":
    if not base:
        note = "no recorded host:port to prove the base URL is ferry's"
    elif cfg.get("openAiBaseUrl") == ferry_url:
        # The exact key set `ferry cline` writes (DESIGN §2), no more.
        for k in ("actModeApiProvider", "planModeApiProvider", "openAiBaseUrl",
                  "actModeOpenAiModelId", "planModeOpenAiModelId",
                  "openAiHeaders", "welcomeViewCompleted"):
            if k in cfg:
                del cfg[k]
                removed.append(k)
elif kind == "secrets":
    v = cfg.get("openAiApiKey")
    # "local" is always provably ferry's spelling; anything else must equal
    # the master_key a record actually holds. A user's own OpenAI key never
    # matches either and survives.
    if isinstance(v, str) and (v == "local" or (key and v == key)):
        del cfg["openAiApiKey"]
        removed.append("openAiApiKey")
elif kind == "providers":
    provs = cfg.get("providers")
    entry_url = None
    if isinstance(provs, dict):
        entry = provs.get("openai-compatible")
        if isinstance(entry, dict) and isinstance(entry.get("settings"), dict):
            entry_url = entry["settings"].get("baseUrl")
    if not base:
        note = "no recorded host:port to prove the entry is ferry's"
    elif entry_url == ferry_url and isinstance(provs, dict):
        del provs["openai-compatible"]
        removed.append("providers.openai-compatible")
    # Independent guard by design: lastUsedProvider goes only while it still
    # names the openai-compatible entry ferry selected.
    if cfg.get("lastUsedProvider") == "openai-compatible":
        del cfg["lastUsedProvider"]
        removed.append("lastUsedProvider")

if not removed:
    if note:
        print(f"    {note[0].upper()}{note[1:]} — file left unchanged.")
    else:
        print("    Nothing provably ferry's — file left unchanged.")
    sys.exit(0)

with open(path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
for k in removed:
    print(f"    Removed '{k}'")
PYEOF
}

if [[ -d "$CLINE_DATA" ]]; then
  echo ">>> Unwiring the Cline (VS Code) provider files under $CLINE_DATA ..."
  for spec in \
    "$CLINE_DATA/globalState.json|globalstate" \
    "$CLINE_DATA/secrets.json|secrets" \
    "$CLINE_DATA/settings/providers.json|providers"
  do
    c_path="${spec%%|*}"; c_kind="${spec#*|}"
    echo "    -> $c_path"
    if [[ ! -f "$c_path" ]]; then
      echo "       Not present — skipping."
      continue
    fi
    # Snapshots first: restoring the pre-ferry state beats any strip. The Om
    # glob flag sorts by mtime ascending, so the LAST entry is the newest.
    c_baks=("$c_path".*.ferry.bak(NOm))
    if [[ ${#c_baks} -gt 0 ]]; then
      c_newest="${c_baks[-1]}"
      if [[ $DRY_RUN -eq 1 ]]; then
        echo "       [dry-run] would restore ${c_newest##*/} into $c_path"
        echo "       [dry-run] would delete ${#c_baks} ferry snapshot(s)"
      else
        run cp "$c_newest" "$c_path"
        for c_b in "${c_baks[@]}"; do run rm -f "$c_b"; done
        echo "       Restored ${c_newest##*/} (newest pre-ferry snapshot)"
        echo "       Removed ${#c_baks} ferry snapshot(s)"
      fi
      continue
    fi
    if [[ $DRY_RUN -eq 1 ]]; then
      case "$c_kind" in
        globalstate) c_probe='"openAiBaseUrl"' ;;
        secrets)     c_probe='"openAiApiKey"' ;;
        providers)   c_probe='"openai-compatible"' ;;
      esac
      if grep -q "$c_probe" "$c_path" 2>/dev/null; then
        echo "       [dry-run] would strip the ferry keys from $c_path (ownership-guarded)"
      else
        echo "       Nothing ferry-shaped found — file would be left alone."
      fi
      continue
    fi
    unwire_cline_file "$c_path" "$c_kind" "$CLINE_BASE" "$CLINE_KEY"
  done
else
  echo ">>> Cline (VS Code): $CLINE_DATA not present, skipping."
fi
echo ""

# --- 5c. Unwire Prime Agent ----------------------------------------------------
# `ferry prime` adds ONE provider, providers.ferry, to Prime Agent's models.json
# (default ~/.prime/agent/models.json, or $PRIME_AGENT_CODING_AGENT_DIR, or the
# models_path section 2c recorded) and keeps a models.json.<UTC>.ferry.bak
# snapshot beside it before every content change. NEVER rm -rf ~/.prime: the
# user's sessions and login live there. models.json itself is never deleted —
# the user may have their own providers in it. Order:
#   - snapshots present -> restore the NEWEST one's content, delete every
#     snapshot (same posture as the Cline unwire above), then run the guarded
#     strip below on the result so a snapshot that itself still carried an
#     older ferry provider cannot leave it behind;
#   - no snapshots      -> the guarded strip alone.
# The guarded strip removes only providers.ferry, and only while it proves out
# as ferry's: baseUrl equals the recorded http://host:port/v1 (or, with no
# record, the entry carries ferry's X-Ferry-Client header). It is a TEXT edit,
# so the file's comments, trailing commas, other providers and formatting
# survive byte for byte (the file is JSONC); the result is re-parsed against
# the original before anything is written, and anything unparseable is left
# untouched.
PRIME_BASE=""
[[ -n "$PRIME_HOST" && -n "$PRIME_PORT" ]] && PRIME_BASE="$PRIME_HOST:$PRIME_PORT"
PRIME_FILE="${PRIME_MODELS:-${PRIME_AGENT_CODING_AGENT_DIR:-$HOME/.prime/agent}/models.json}"
unwire_prime_models() {   # <path> <host:port or empty>
  python3 - "$1" "$2" <<'PYEOF'
import json, re, sys

path, base = sys.argv[1], sys.argv[2]
ferry_url = f"http://{base}/v1" if base else ""

class Bad(Exception):
    pass

def skip_ws(t, i):
    n = len(t)
    while i < n:
        c = t[i]
        if c in " \t\r\n\ufeff":
            i += 1
        elif t.startswith("//", i):
            j = t.find("\n", i)
            i = n if j < 0 else j + 1
        elif t.startswith("/*", i):
            j = t.find("*/", i + 2)
            if j < 0:
                raise Bad("unterminated /* comment")
            i = j + 2
        else:
            break
    return i

def end_string(t, i):
    j = i + 1
    while j < len(t):
        if t[j] == "\\":
            j += 2
        elif t[j] == '"':
            return j + 1
        else:
            j += 1
    raise Bad("unterminated string")

SCALAR = re.compile(r"-?\d[\d.eE+\-]*|true|false|null")

def parse_value(t, i):
    i = skip_ws(t, i)
    if i >= len(t):
        raise Bad("unexpected end of file")
    c = t[i]
    if c == "{":
        return parse_object(t, i)[0]
    if c == "[":
        i += 1
        while True:
            i = skip_ws(t, i)
            if i >= len(t):
                raise Bad("unterminated array")
            if t[i] == "]":
                return i + 1
            i = skip_ws(t, parse_value(t, i))
            if i < len(t) and t[i] == ",":
                i += 1
            elif i < len(t) and t[i] != "]":
                raise Bad("expected , or ] in array")
    if c == '"':
        return end_string(t, i)
    m = SCALAR.match(t, i)
    if not m:
        raise Bad(f"unexpected character {c!r}")
    return m.end()

def parse_object(t, i):
    """(index past the closing brace, members); member = (key, key_start,
    value_start, value_end)."""
    members = []
    i += 1
    while True:
        i = skip_ws(t, i)
        if i >= len(t):
            raise Bad("unterminated object")
        if t[i] == "}":
            return i + 1, members
        if t[i] != '"':
            raise Bad("expected a string key")
        ks = i
        ke = end_string(t, i)
        k = json.loads(t[i:ke])
        i = skip_ws(t, ke)
        if i >= len(t) or t[i] != ":":
            raise Bad("expected ':' after a key")
        vs = skip_ws(t, i + 1)
        ve = parse_value(t, vs)
        members.append((k, ks, vs, ve))
        i = skip_ws(t, ve)
        if i < len(t) and t[i] == ",":
            i += 1
        elif i < len(t) and t[i] != "}":
            raise Bad("expected , or } in object")

def strip_jsonc(t):
    out, i, n = [], 0, len(t)
    while i < n:
        c = t[i]
        if c == '"':
            j = end_string(t, i)
            out.append(t[i:j]); i = j
        elif c == "/" or c in " \t\r\n\ufeff":
            j = skip_ws(t, i)
            if j > i:
                out.append(" "); i = j
            else:
                out.append(c); i += 1
        elif c == ",":
            j = skip_ws(t, i + 1)
            if not (j < n and t[j] in "}]"):
                out.append(c)
            i += 1
        else:
            out.append(c); i += 1
    return "".join(out)

def loads(t):
    try:
        return json.loads(strip_jsonc(t))
    except (ValueError, IndexError) as e:
        raise Bad(str(e))

def leave(msg):
    print(f"    {msg} — file left unchanged.")
    sys.exit(0)

try:
    with open(path, encoding="utf-8") as f:
        text = f.read()
    doc = loads(text)
    if not isinstance(doc, dict):
        raise Bad("top level is not a JSON object")
    provs = doc.get("providers")
    if not isinstance(provs, dict) or "ferry" not in provs:
        leave("No ferry provider present")
    entry = provs["ferry"]
    if not isinstance(entry, dict):
        leave("providers.ferry is not an object")
    hdrs = entry.get("headers") if isinstance(entry.get("headers"), dict) else {}
    if base:
        proven = entry.get("baseUrl") == ferry_url
        why = "its baseUrl is not the recorded ferry host"
    else:
        proven = "X-Ferry-Client" in hdrs
        why = "no recorded host:port and no X-Ferry-Client header to prove it is ferry's"
    if not proven:
        leave(f"providers.ferry left in place ({why})")

    start = skip_ws(text, 0)
    _, top = parse_object(text, start)
    pm = next(m for m in top if m[0] == "providers")
    pend, pmembers = parse_object(text, pm[2])
    idx = next(i for i, m in enumerate(pmembers) if m[0] == "ferry")
    key, ks, vs, ve = pmembers[idx]
    # Remove from the member's key to the end of its value, plus one adjacent
    # comma: the trailing one when there is one, else the previous member's.
    k = skip_ws(text, ve)
    lo, hi = ks, ve
    if k < len(text) and text[k] == ",":
        hi = k + 1
    elif idx > 0:
        prev_end = pmembers[idx - 1][3]
        c = skip_ws(text, prev_end)
        if c < len(text) and text[c] == ",":
            lo = c
    # Swallow the member's own line when it stood alone on it.
    ls = text.rfind("\n", 0, lo) + 1
    le = text.find("\n", hi)
    if (le >= 0 and text[ls:lo].strip() == "" and text[hi:le].strip() == ""):
        lo, hi = ls, le + 1
    new = text[:lo] + text[hi:]
    want = json.loads(json.dumps(doc))
    del want["providers"]["ferry"]
    if loads(new) != want:
        raise Bad("the edit did not round-trip")
except Bad as e:
    leave(f"Could not edit safely ({e})")
except OSError as e:
    leave(f"Could not read ({e})")

with open(path, "w", encoding="utf-8") as f:
    f.write(new)
print("    Removed 'providers.ferry'")
PYEOF
}

if [[ -f "$PRIME_FILE" ]]; then
  echo ">>> Unwiring the ferry provider from Prime Agent's $PRIME_FILE ..."
  p_baks=("$PRIME_FILE".*.ferry.bak(NOm))
  if [[ $DRY_RUN -eq 1 ]]; then
    if [[ ${#p_baks} -gt 0 ]]; then
      echo "    [dry-run] would restore ${p_baks[-1]##*/} into $PRIME_FILE"
      echo "    [dry-run] would delete ${#p_baks} ferry snapshot(s)"
    fi
    if grep -q '"ferry"' "$PRIME_FILE" 2>/dev/null; then
      echo "    [dry-run] would strip providers.ferry from $PRIME_FILE (ownership-guarded)"
    else
      echo "    Nothing ferry-shaped found — file would be left alone."
    fi
  else
    if [[ ${#p_baks} -gt 0 ]]; then
      p_newest="${p_baks[-1]}"
      run cp "$p_newest" "$PRIME_FILE"
      for p_b in "${p_baks[@]}"; do run rm -f "$p_b"; done
      echo "    Restored ${p_newest##*/} (newest pre-ferry snapshot)"
      echo "    Removed ${#p_baks} ferry snapshot(s)"
    fi
    unwire_prime_models "$PRIME_FILE" "$PRIME_BASE"
  fi
else
  echo ">>> Prime Agent: $PRIME_FILE not present — skipping."
fi
echo ""

# --- 6. Remove the skill/command files installed into opencode's global dirs
echo ">>> Removing the bundled opencode skills and commands"
echo "    (/fan-out + spawning-subagents + using-the-goal-plugin)..."
# Both spellings: opencode accepts `skill/` and `skills/`, and the two installers
# disagree — client-bootstrap.sh writes the plural, `ferry opencode`'s host-side
# guardrail install writes the singular. Removing only one leaves the other
# loading on every session, which is exactly the trace this script exists to
# clear on a machine that has been both a host and a client.
for p in \
  "$HOME/.config/opencode/command/fan-out.md" \
  "$HOME/.config/opencode/skills/spawning-subagents/SKILL.md" \
  "$HOME/.config/opencode/skill/spawning-subagents/SKILL.md" \
  "$HOME/.config/opencode/skills/using-the-goal-plugin/SKILL.md" \
  "$HOME/.config/opencode/skill/using-the-goal-plugin/SKILL.md"
do
  if [[ -f "$p" ]]; then
    run rm -f "$p"
    echo "    Removed $p"
  else
    echo "    Not present: $p"
  fi
done
# Remove the skill dir only if we just emptied it (never rmdir a dir that may
# hold user files).
for d in \
  "$HOME/.config/opencode/skills/spawning-subagents" \
  "$HOME/.config/opencode/skill/spawning-subagents" \
  "$HOME/.config/opencode/skills/using-the-goal-plugin" \
  "$HOME/.config/opencode/skill/using-the-goal-plugin"
do
  if [[ -d "$d" ]]; then
    run rmdir "$d" 2>/dev/null || true
  fi
done
echo ""

echo "================================================================="
if [[ $DRY_RUN -eq 1 ]]; then
  echo "DRY RUN COMPLETE — re-run without --dry-run to apply."
elif [[ $RC_DAMAGED -eq 1 ]]; then
  echo "CLEANUP DONE EXCEPT ~/.zshrc: it was left as it is (see the ERROR above)."
else
  echo "\033[1;32mCLEANUP COMPLETE\033[0m"
fi
echo "Left in place on purpose:"
echo "  - the opencode binary itself (it is not ferry's)"
[[ $FULL -eq 0 ]] && echo "  - $OC_DATA (your session history; --full --yes removes it)"
echo "  - ~/.cline itself (Cline chat history/checkpoints are not ferry's;"
echo "    only the ferry provider wiring was unwired above)"
echo "  - ~/.codex itself (Codex config/login/history are not ferry's; only the"
echo "    codex-ferry wrapper block was stripped from ~/.zshrc)"
echo "  - ~/.prime itself and Prime Agent's models.json (only providers.ferry was"
echo "    unwired; your other providers stay)"
echo "  - every agentic coding CLI's own config and login (pi, gemini, aider, ...;"
echo "    only the <client>-ferry wrappers and ferry's own provider entries went)"
echo "  - the ~/.zshrc.ferry.*.bak backups, if any (they can hold a ferry key; delete"
echo "    them once ~/.zshrc looks right)"
echo "Open a NEW terminal so the stripped wrappers/aliases unload."
echo "================================================================="
[[ $RC_DAMAGED -eq 0 ]] || exit 1

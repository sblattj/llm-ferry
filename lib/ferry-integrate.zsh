# _ferry_install_opencode_guardrails — put the local-lane guardrails where
# opencode will actually read them: the /fan-out command and the
# spawning-subagents skill.
#
# These shipped ONLY in client-bootstrap.sh, so every CLIENT got them and the
# HOST never did — even though `ferry opencode` deliberately wires the host to
# its own endpoint, so the host drives local lanes exactly like a client does.
# On this host that meant the documented mitigation for malformed/looping `task`
# calls had never been installed on the machine reporting the problem.
#
# opencode documents these as `~/.config/opencode/command(s)/<name>.md` and
# `~/.config/opencode/skill(s)/<name>/SKILL.md` — both spellings are accepted,
# and both are GLOBAL paths, independent of $OPENCODE_CONFIG. So this installs
# to the stock location even on a host whose config lives elsewhere.
#
# Source of truth is the repo (opencode/command, opencode/skills). On a client
# there is no checkout, so this no-ops and client-bootstrap.sh's embedded copies
# remain the client path.
_ferry_install_opencode_guardrails() {
  local src_cmd="$APP_DIR/opencode/command/fan-out.md"
  local src_skill="$APP_DIR/opencode/skills/spawning-subagents/SKILL.md"
  if [[ ! -f "$src_cmd" || ! -f "$src_skill" ]]; then
    return 0   # no checkout here (a client) — nothing to install from
  fi
  local dst_cmd="$HOME/.config/opencode/command"
  local dst_skill="$HOME/.config/opencode/skill/spawning-subagents"
  mkdir -p "$dst_cmd" "$dst_skill"
  cp "$src_cmd"   "$dst_cmd/fan-out.md"
  cp "$src_skill" "$dst_skill/SKILL.md"
  echo ">>> opencode guardrails installed:"
  echo "    $dst_cmd/fan-out.md"
  echo "    $dst_skill/SKILL.md"
  echo "    (the recipe must ride in the USER message — that is what /fan-out does;"
  echo "     putting it in system instructions measured WORSE.)"
  # The goal-plugin skill rides along: `ferry install` reaches THIS function and
  # never runs cmd_opencode (they are sibling top-level dispatch entries), so
  # without this call a freshly installed host has the fan-out guardrails and no
  # goal doctrine until someone happens to run `ferry opencode`.
  _ferry_install_goal_skill
}

# _ferry_install_goal_skill — put the goal-plugin USAGE skill where opencode will
# actually read it, next to the guardrails above.
#
# The plugin ships the loop MECHANICS and nothing else: it injects the
# <goal_continuation> block, exposes the goal_* tools and draws the sidebar. It
# never teaches how big a plan step should be, what counts as evidence for one,
# or what the [goal:evidence] / [goal:complete] / [goal:blocked] markers and the
# budget actually mean. A model handed the tools without that doctrine writes a
# forty-step plan, marks a step done because the code "looks right", and never
# emits [goal:blocked] at all. So the skill rides WITH the plugin: every host
# whose config ferry wires /goal into gets the doctrine in the same run.
#
# Source of truth is opencode/skills/using-the-goal-plugin/SKILL.md in this
# checkout — edit it there, not at the destination, which is overwritten on
# every run. A client has no checkout, so this says so and no-ops;
# client-bootstrap.sh ships the client's copy from its own heredoc — in its
# DEFAULT scope only, which is why the no-checkout line names that scope
# instead of promising the file outright: under --profiles-only the bootstrap
# deliberately ships no skill, and a promise here would be contradicted by the
# bootstrap's own report five lines later.
#
# Provenance: that file is a verbatim copy of skills/using-the-goal-plugin/SKILL.md
# at tag v1.5.3 of sblattj/opencode-goal-pro-max-complete-plugin (the pinned
# GOAL_PLUGIN_REF). Bumping the ref means re-copying it from the new tag, and
# client-bootstrap.sh's GOALSKILL heredoc with it.
#
# The destination is a GLOBAL opencode path, independent of $OPENCODE_CONFIG,
# and singular `skill/` like the guardrails installer — so it lands where
# opencode looks even on a host whose config lives in a dotfiles directory.
typeset -g _FERRY_GOAL_SKILL_DONE=0
_ferry_install_goal_skill() {
  # Both entry points can fire in one process (`ferry install` reaches the
  # guardrails installer, which calls this). A second copy is harmless; a second
  # report line is noise, so the first call wins.
  (( _FERRY_GOAL_SKILL_DONE )) && return 0
  _FERRY_GOAL_SKILL_DONE=1
  # ...but the guard is per-PROCESS, and the scripts that drive the takeover
  # (host-reset.sh, client-bootstrap.sh, client-reset.sh) run `ferry opencode`
  # once per config target — three or four fresh processes that would each
  # print this line while reporting the same single install. Those scripts
  # report the skill themselves, so they set FERRY_GOAL_SKILL_QUIET=1 to say
  # "I already told the operator". It silences the REPORT LINE ONLY: the copy
  # below still happens, on every target, exactly as it would otherwise.
  local quiet="${FERRY_GOAL_SKILL_QUIET:-}"
  local src="$APP_DIR/opencode/skills/using-the-goal-plugin/SKILL.md"
  if [[ ! -f "$src" ]]; then
    [[ -n "$quiet" ]] || \
      echo "    Skill:   using-the-goal-plugin not installed here (no checkout); the client copy ships in client-bootstrap.sh's default scope"
    return 0
  fi
  local dst="$HOME/.config/opencode/skill/using-the-goal-plugin"
  mkdir -p "$dst"
  cp "$src" "$dst/SKILL.md"
  [[ -n "$quiet" ]] || echo "    Skill:   ~/.config/opencode/skill/using-the-goal-plugin/SKILL.md"
}

# _ferry_install_host_wrappers — put the `opencode-cloud` / `opencode-local` /
# `opencode-super` shell functions in the HOST's ~/.zshrc.
#
# The same gap as the guardrails above, one layer out: the wrappers were written
# ONLY by client-bootstrap.sh, so every client got them and the host never did.
# Confirmed by absence rather than assumed — host-bootstrap.sh contains no
# occurrence of "opencode" at all, and host-reset.sh writes the profile JSONs
# but never touches ~/.zshrc. So the host ended up with the FILES the wrappers
# select between and no way to select between them.
#
# Marker discipline is the whole point. client-bootstrap.sh strips a previous
# block by EXACT string compare on "# >>> ferry opencode profiles >>>", and
# client-cleanup.sh compares the same way. Writing a host block under any other
# marker means neither tool can see it, and the next client bootstrap appends a
# SECOND block defining the same functions (the later definition wins, so the
# duplicate is invisible until the two disagree). This writes the canonical
# marker for exactly that reason, and additionally absorbs the "(host)" variant
# that hand-wiring produced before this function existed.
#
# Named wrappers only, no bare `opencode()`. This matches the client's
# --profiles-only scope: a host that exports OPENCODE_CONFIG has chosen its
# default deliberately, and wrapping bare `opencode` would fight that choice.
FERRY_OC_MARK_START="# >>> ferry opencode profiles >>>"
FERRY_OC_MARK_END="# <<< ferry opencode profiles <<<"

_ferry_install_host_wrappers() {
  local rc="$HOME/.zshrc"
  touch "$rc"

  # Strip the canonical block AND the legacy "(host)" variant, then re-add. Both
  # spellings go, or absorbing the legacy one would just leave two again.
  python3 - "$rc" "$FERRY_OC_MARK_START" "$FERRY_OC_MARK_END" <<'PYEOF'
import sys
rc, start, end = sys.argv[1], sys.argv[2], sys.argv[3]

# The hand-wired spelling this function exists to absorb. Neither
# client-bootstrap.sh nor client-cleanup.sh can match it, because both compare
# marker lines for exact equality.
legacy_start = "# >>> ferry opencode profiles (host) >>>"
legacy_end = "# <<< ferry opencode profiles (host) <<<"

with open(rc) as f:
    lines = f.readlines()

out, skip = [], False
for ln in lines:
    s = ln.rstrip("\n")
    if s in (start, legacy_start):
        skip = True
        continue
    if s in (end, legacy_end):
        skip = False
        continue
    if not skip:
        out.append(ln)

# A stray `alias opencode-cloud=` / `alias opencode-local=` / `alias
# opencode-super=` ABOVE a function of the same name makes zsh expand the alias
# inside `name() {`, which is a parse error on every subsequent
# `source ~/.zshrc`. client-bootstrap.sh strips these for the same reason.
def is_legacy_alias(l):
    t = l.lstrip()
    return (t.startswith("alias opencode-cloud=")
            or t.startswith("alias opencode-local=")
            or t.startswith("alias opencode-super="))

out = [l for l in out if not is_legacy_alias(l)]

while out and out[-1].strip() == "":
    out.pop()
with open(rc, "w") as f:
    f.writelines(out)
    if out:
        f.write("\n")
PYEOF
  if (( $? != 0 )); then
    echo "    WARNING: could not rewrite $rc; leaving the shell wrappers alone." >&2
    return 1
  fi

  # QUOTED heredoc: written verbatim, so the $HOME and $@ inside the functions
  # survive into the file instead of being expanded now.
  cat <<'EOF' >> "$rc"
# >>> ferry opencode profiles >>>
# Installed by `ferry update` / host-reset.sh on the HOST. The profile FILES
# these select between are written by `ferry opencode` in the same pass.
#
# There is deliberately no bare `opencode` function: an explicit OPENCODE_CONFIG
# is the host's own choice and ferry does not override it.
unalias opencode-cloud opencode-local opencode-super 2>/dev/null

# opencode-cloud: heavy drives (build/plan); flash handles `light` (tasks rated
# 0-50) and explore; medium handles `standard` (51-100) when advertised;
# super-flash handles compaction and title/summary. The built-in `general`
# subagent is DISABLED. Older or unreachable hosts put standard on flash too.
opencode-cloud() {
  OPENCODE_CONFIG="$HOME/.config/ferry/opencode-cloud.json" command opencode "$@"
}

# opencode-local: the GPU pair — local-orch drives, local-sub runs the fan-out.
# Nothing leaves this machine.
opencode-local() {
  OPENCODE_CONFIG="$HOME/.config/ferry/opencode-local.json" command opencode "$@"
}

# opencode-super: heavy drives; super-flash runs the fan-out AND the
# housekeeping. The cheapest cloud profile.
opencode-super() {
  OPENCODE_CONFIG="$HOME/.config/ferry/opencode-super.json" command opencode "$@"
}
# <<< ferry opencode profiles <<<
EOF

  echo ">>> opencode shell wrappers installed in $rc:"
  echo "    opencode-cloud   -> cloud lanes: heavy drives; flash light+explore; medium standard; super-flash compaction/title/summary; general disabled"
  echo "    opencode-super   -> cloud pair: heavy drives, super-flash fans out"
  echo "    opencode-local   -> GPU pair:   local-orch drives, local-sub fans out"
  echo "    (bare 'opencode' is untouched — run: source $rc)"
}

cmd_env() {
  # Emit shell 'export' lines so a client routes its downloads through the host's
  # forward proxy (see 'ferry serve-proxy'). Designed for:  eval "$(ferry env ...)".
  # stdout stays PURELY eval-able; any human hint goes to stderr.
  local host="" proxy_port="" hf_port="" do_write=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --host)       host="$2"; shift 2 ;;
      --proxy-port) proxy_port="$2"; shift 2 ;;
      --hf-port)    hf_port="$2"; shift 2 ;;
      --write)      do_write=1; shift ;;
      *)            echo "Unknown option: $1" >&2; exit 1 ;;
    esac
  done

  # Resolve the host: --host wins, else the client profile's CLIENT_HOST.
  local H="${host:-$CLIENT_HOST}"
  if [[ -z "$H" ]]; then
    echo "Error: no host given. Pass --host H, or configure ~/.config/ferry/client.json first." >&2
    exit 1
  fi
  local PP="${proxy_port:-$PROXY_PORT}"
  local HFP="${hf_port:-$HF_PORT}"

  # The export block. Built with an expanding heredoc so $H/$PP/$HFP interpolate.
  local block
  block=$(cat <<EOF
export HTTP_PROXY="http://$H:$PP"
export HTTPS_PROXY="http://$H:$PP"
export http_proxy="http://$H:$PP"
export https_proxy="http://$H:$PP"
export ALL_PROXY="http://$H:$PP"
export HF_ENDPOINT="http://$H:$HFP"
export NO_PROXY="localhost,127.0.0.1,::1,$H"
export no_proxy="localhost,127.0.0.1,::1,$H"
EOF
)

  if (( do_write )); then
    local rc="$HOME/.zshrc"
    local start="# >>> ferry env >>>"
    local end="# <<< ferry env <<<"
    touch "$rc"
    # Strip any existing ferry env block (inclusive of its markers) before re-adding.
    python3 - "$rc" "$start" "$end" <<'PYEOF'
import sys
rc, start, end = sys.argv[1], sys.argv[2], sys.argv[3]
with open(rc) as f:
    lines = f.readlines()
out, skip = [], False
for ln in lines:
    s = ln.rstrip("\n")
    if s == start:
        skip = True
        continue
    if s == end:
        skip = False
        continue
    if not skip:
        out.append(ln)
while out and out[-1].strip() == "":
    out.pop()
with open(rc, "w") as f:
    f.writelines(out)
    if out:
        f.write("\n")
PYEOF
    {
      echo "$start"
      echo "$block"
      echo "$end"
    } >> "$rc"
    echo ">>> Appended ferry env block to $rc (host $H). Run: source $rc"
  else
    print -r -- "$block"
    echo "# eval \"\$(ferry env)\" then run your uv/hf tool (downloads route via $H)" >&2
  fi
}

# _ferry_goal_cache_root: the installed package inside opencode's per-spec cache
# directory. 1.x installs straight into it. 2.x makes a directory per install,
# named by a millisecond timestamp, so the newest one is the one in use. Call it
# AFTER the install: before it, the 2.x directory does not exist yet.
_ferry_goal_cache_root() {
  local dir="$1" pkg="$2"
  local -a stamped
  stamped=( "$dir"/<->(N/nOn) )
  (( ${#stamped} )) && dir="${stamped[1]}"
  print -r -- "$dir/node_modules/$pkg"
}

# _ferry_preinstall_goal_plugin — install the goal plugin NOW, through the
# production loader, so a broken spec surfaces at `ferry opencode` time instead
# of never.
#
# The install command differs by major version, and each rejects the other's
# (issue #10): 1.x takes `opencode plugin '<spec>' --global`, 2.x takes
# `opencode plugin add '<spec>'`. The python block in cmd_opencode picks the form
# together with the spec, from `opencode --version`.
#
# That command is the ONLY entry point that prints the real install error on 1.x. Inside a normal opencode start a plugin failure is
# published as a Session event and never logged (packages/opencode/src/plugin/
# index.ts:198-201 -> :139-141, with no-op start/missing reporters at :191-192),
# the entry is dropped (loader.ts:234) and npm-source plugins are never retried
# (loader.ts:178) — which is exactly how v1.29.4's unloadable spec survived a
# release. "The cache directory has files in it" is not evidence of anything:
# the whole failure mode is a complete package on disk that opencode discards.
#
# The command also PATCHES a config to add the plugin, which we do not want —
# ferry has already written the config — so it runs against a throwaway
# XDG_CONFIG_HOME/XDG_DATA_HOME/XDG_STATE_HOME with OPENCODE_CONFIG unset, and
# its config patch lands in the sandbox. XDG_CACHE_HOME is deliberately NOT
# overridden: the package cache is the shared real one, and populating it is the
# entire point of doing this early.
#
# 120 s wall clock, without `timeout` (macOS ships none) and without `kill -0`
# (a finished background child stays a zombie until `wait`, so kill -0 reports
# it alive for the whole budget). A completion sentinel file is the observable.
#
# NEVER fails the caller: the config was written correctly either way, and an
# offline laptop must not turn a good bootstrap into a red one.
_ferry_preinstall_goal_plugin() {
  local spec="$1" ref="$2" pkg="$3" cache_dir="$4" form="$5"
  local -a install_cmd
  if [[ "$form" == add ]]; then
    install_cmd=(plugin add "$spec")
  else
    install_cmd=(plugin "$spec" --global)
  fi
  local sandbox log rcfile pid rc=124 waited=0
  sandbox="$(mktemp -d -t ferry-goal-oc)" || return 0
  log="$sandbox/install.log"
  rcfile="$sandbox/rc"
  echo "    Plugin:  pre-installing $spec"
  # ferry runs under `set -eu`. A FAILING install is the whole point of this
  # pass, so every step that can legitimately return non-zero — the install
  # itself, the kill after a timeout, and the wait on a child that exited 1 —
  # has to be shielded, or errexit tears the command down before it can report.
  (
    local child_rc=0
    unset OPENCODE_CONFIG
    export XDG_CONFIG_HOME="$sandbox/config"
    export XDG_DATA_HOME="$sandbox/data"
    export XDG_STATE_HOME="$sandbox/state"
    mkdir -p "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_STATE_HOME"
    opencode "${install_cmd[@]}" >"$log" 2>&1 || child_rc=$?
    print -r -- "$child_rc" >"$rcfile"
  ) &
  pid=$!
  while (( waited < 120 )); do
    if [[ -f "$rcfile" ]]; then
      break
    fi
    sleep 1
    waited=$(( waited + 1 ))
  done
  if [[ -f "$rcfile" ]]; then
    rc="$(<"$rcfile")"
  else
    pkill -P "$pid" >/dev/null 2>&1 || true
    kill -TERM "$pid" >/dev/null 2>&1 || true
  fi
  wait "$pid" >/dev/null 2>&1 || true

  # Verify against the CACHE, not against the exit code: a zero exit with an
  # empty node_modules is the interrupted-install state opencode never heals.
  local root cmd_label="opencode plugin"
  root="$(_ferry_goal_cache_root "$cache_dir" "$pkg")"
  [[ "$form" == add ]] && cmd_label="opencode plugin add"
  python3 - "$root" "$ref" "$pkg" "$rc" "$log" "$cmd_label" <<'PYEOF'
import json, os, sys

root, ref, pkg, rc_raw, log, cmd = sys.argv[1:7]
try:
    rc = int(rc_raw)
except ValueError:
    rc = 1

manifest = os.path.join(root, "package.json")
want = ref[1:] if ref.startswith("v") else ref

problems, version = [], None
if rc == 124:
    problems.append(f"`{cmd}` did not finish within 120s")
elif rc != 0:
    problems.append(f"`{cmd}` exited {rc}")
if os.path.exists(manifest):
    try:
        version = json.load(open(manifest)).get("version")
    except Exception as e:
        problems.append(f"{manifest} is unreadable ({e})")
else:
    problems.append(f"missing {manifest}")
if version and version != want:
    problems.append(f"cache holds version {version}, expected {want}")
# Both halves: the server plugin AND the tui sidebar module. A package missing
# dist/goal-tui.js loads the /goal command and no sidebar, which is exactly the
# kind of half-success that reads as working.
for half in ("dist/goal-plugin.js", "dist/goal-tui.js"):
    if not os.path.exists(os.path.join(root, half)):
        problems.append(f"missing {half}")

if not problems:
    print(f"    Plugin:  installed {pkg} {version} (ready for next opencode start)")
else:
    print(f"    WARNING: the goal plugin is NOT installed: {'; '.join(problems)}")
    try:
        tail = [l.rstrip() for l in open(log).read().splitlines() if l.strip()][-6:]
    except OSError:
        tail = []
    for line in tail:
        print(f"             {line}")
    print("             opencode will retry on next start.")
PYEOF

  rm -rf "$sandbox"
  return 0
}

# _ferry_sync_goal_tui_copy — refresh ferry's colon-free COPY of the installed
# goal plugin and point tui.json at it.
#
# The TUI half of a plugin cannot be loaded out of opencode's package cache: the
# canonical spec's cache directory contains the component
# `<pkg>@https:`, Bun's runtime plugin runner splits a module
# path at the FIRST colon into `namespace:path`, and a file under a colon path
# therefore never reaches opentui's host-module shim
# (packages/opencode/src/plugin/tui/runtime.ts:47) that supplies solid-js. The
# server half loads from that same spec without complaint, which is what made
# the breakage invisible. Full trace, and the one-factor-varied path table, in
# the GOAL_TUI_MARKER comment block in the python above.
#
# So: copy <cache>/node_modules/<pkg> (pkg = GOAL_PLUGIN_PKG, handed in by the
# python block) to $XDG_DATA_HOME/ferry/opencode-goal-plugin, a fixed directory
# name kept across the pro-max rename (no colon,
# no '#'), stamp it with a marker file that proves the copy is ferry's, and
# rewrite the tui.json entry from the spec to a file:// URL for the copy.
#
# Runs AFTER the pre-install, and re-verifies the cache itself rather than
# trusting it - the pre-install may have warned and still left a usable tree,
# or left nothing at all. NEVER fails the caller (ferry runs under `set -eu`,
# lib/ferry-core.zsh:25): a laptop that cannot copy still has a correct config
# and a working /goal command.
_ferry_sync_goal_tui_copy() {
  local spec="$1" ref="$2" pkg="$3" tui_file="$4" tui_dir="$5" cache_root="$6"
  python3 - "$spec" "$ref" "$pkg" "$tui_file" "$tui_dir" "$cache_root" <<'PYEOF' || true
import json, os, pathlib, shutil, sys

spec, ref, pkg, tui_file, tui_dir, cache_root = sys.argv[1:7]
want = ref[1:] if ref.startswith("v") else ref
MARKER = ".ferry-goal-plugin"


def bail(reason):
    print(f"    TUI plugin: not copied ({reason}); tui.json keeps the spec")
    sys.exit(0)


# 1. The SOURCE has to be a complete install of the version we pinned. A
#    half-written cache copied into place is a broken plugin with ferry's name
#    on it.
manifest = os.path.join(cache_root, "package.json")
if not os.path.exists(manifest):
    bail(f"missing {manifest}")
try:
    version = json.load(open(manifest)).get("version")
except Exception as e:
    bail(f"{manifest} is unreadable ({e})")
if version != want:
    bail(f"the cache holds version {version}, expected {want}")
if not os.path.exists(os.path.join(cache_root, "dist", "goal-tui.js")):
    bail(f"missing dist/goal-tui.js under {cache_root}")

# 2. Refuse the two paths that would reproduce the very bug this dodges, and
#    refuse to touch a directory ferry did not create. cmd_opencode already
#    skips the call in the ':'/'#' case (it reported it when it wrote the
#    config); the guard stands so the function is safe called on its own.
if ":" in tui_dir or "#" in tui_dir:
    bail(f"{tui_dir} contains ':' or '#'")
marker = os.path.join(tui_dir, MARKER)
if os.path.exists(tui_dir) and not os.path.isfile(marker):
    print(f"    WARNING: {tui_dir} exists but carries no {MARKER};")
    print("             it is not ferry's, so it is left alone and tui.json keeps the")
    print("             spec. Move it aside to let ferry manage the TUI copy.")
    sys.exit(0)

# 3. Replace wholesale — a merge over an older version leaves stale files.
try:
    if os.path.exists(tui_dir):
        shutil.rmtree(tui_dir)
    os.makedirs(os.path.dirname(tui_dir) or ".", exist_ok=True)
    shutil.copytree(cache_root, tui_dir, symlinks=False)
    with open(marker, "w") as f:
        f.write(f"{spec}\n{ref}\n{pkg}\n")
except Exception as e:
    print(f"    WARNING: could not copy the goal plugin to {tui_dir} ({e});")
    print("             tui.json keeps the spec and the sidebar half will not load.")
    sys.exit(0)

# Verify the COPY, not the source: rmtree+copytree onto a full disk is exactly
# the failure that would otherwise be reported as a success.
try:
    copied = json.load(open(os.path.join(tui_dir, "package.json"))).get("version")
except Exception as e:
    copied = None
if copied != want or not os.path.exists(os.path.join(tui_dir, "dist", "goal-tui.js")):
    print(f"    WARNING: the copy at {tui_dir} is incomplete (version {copied});")
    print("             tui.json keeps the spec.")
    sys.exit(0)

uri = pathlib.Path(tui_dir).as_uri()

# 4. Point tui.json at the copy. No snapshot: the main block snapshotted this
#    exact file moments ago in this same run, and it wrote it as plain JSON.
rewritten = False
if tui_file and os.path.exists(tui_file):
    try:
        with open(tui_file) as f:
            data = json.load(f)
    except Exception as e:
        print(f"    WARNING: {tui_file} is unreadable ({e}); left as it was.")
        data = None
    if isinstance(data, dict) and isinstance(data.get("plugin"), list):
        out = []
        for p in data["plugin"]:
            if isinstance(p, list) and p and p[0] == spec:
                out.append([uri] + list(p[1:]))      # options survive
            elif p == spec:
                out.append(uri)
            else:
                out.append(p)
        seen, deduped = set(), []
        for p in out:
            key = json.dumps(p, sort_keys=True)
            if key in seen:
                continue
            seen.add(key)
            deduped.append(p)
        data["plugin"] = deduped
        try:
            with open(tui_file, "w") as f:
                json.dump(data, f, indent=2)
                f.write("\n")
            rewritten = True
        except OSError as e:
            print(f"    WARNING: could not write {tui_file} ({e}).")

if rewritten:
    print(f"    TUI plugin: {tui_dir} ({copied}) -> {tui_file}")
else:
    print(f"    TUI plugin: {tui_dir} ({copied})")
PYEOF
  return 0
}

cmd_opencode() {
  # [Client] Take this machine's opencode config over so EVERY agent routes
  # through the host's ferry endpoint, addressed by LANE NAME only.
  #
  # A ferry client knows agent lanes, never a real model:
  #
  #   driver       build / plan                      heavy       local-orch
  #   light        light   (complexity 0-50)         flash       local-sub
  #   standard     standard (complexity 51-100)      medium*     local-sub
  #   explore      explore                           flash       local-sub
  #   compaction   compaction                        super-flash local-sub
  #   housekeeper  title / summary                   super-flash local-sub
  #
  # opencode's built-in `general` subagent is DISABLED — the fan-out worker is
  # split into two custom subagents banded by complexity, because opencode's
  # task tool has no model parameter: the driver picks an AGENT NAME, and each
  # agent is pinned to exactly one lane here.
  #
  # * `medium` is used only when the host catalogue advertises it. Older or
  # unreachable hosts retain flash for standard rather than receiving a broken
  # new lane reference.
  #
  # Compaction fires on its own schedule and carries the ENTIRE transcript, so
  # cloud uses the super-flash housekeeping lane. On the GPU pair there is no
  # third lane, so all non-driver agents share local-sub.
  #
  # A real model id must NEVER reach a client config. The host re-points a lane
  # whenever the economics change; a client that named the model would keep
  # asking for something the catalogue no longer advertises. Which model sits
  # behind a lane is the host's business and is not discoverable from here.
  #
  # Two keys are ferry's and get replaced outright:
  #   model       -> ferry/<driver>
  #   small_model -> ferry/<housekeeper>
  # Two are shared, and only ferry's part of them is touched (issue #9):
  #   permission  -> "allow" when the config has none; any existing value stays
  #   agent       -> six built-ins pinned, `general` disabled, and the two
  #                  custom `light`/`standard` subagents declared (see the
  #                  AGENTS lists below). Other agents stay, and so does every
  #                  other key on ferry's own agents, permission rules included.
  #                  wire_agents() says how ferry tells its entries apart.
  # provider.ferry.options.headers is ours too, rewritten every run alongside
  # baseURL/apiKey (see the prov["ferry"] block below) - it carries this
  # machine's identity and a one-shot fleet override, never a real model id.
  # `plugin` gets the goal plugin appended only when no entry already IS that
  # plugin. A LOCAL install of it (a path or file:// URL: the pro-max plugin's
  # own installer, a dev checkout, a private fork) wins outright - the file then
  # gets NO remote spec, and any remote goal spec already in it is removed and
  # its cache purged; in tui.json ferry's managed-copy entry goes too, and the
  # pre-install and TUI-copy refresh are skipped. On
  # OpenCode 2 the spec is `<pkg>@<version>` (see GOAL_PLUGIN_NPM). On 1.x it is
  # the NAME-PREFIXED TARBALL form
  # `opencode-goal-pro-max-complete-plugin@https://github.com/.../vX.Y.Z.tar.gz`, because on
  # opencode 1.18.29 a bare `github:` spec installs to disk and is then silently
  # discarded, and any git spec dies in pacote's prepare step - see the
  # GOAL_PLUGIN comment block for the file:line trace. Every earlier spelling
  # ferry ever wrote is rewritten to it on every run, and the ref is pinned
  # because the spec string IS opencode's cache key.
  # The plugin is ALSO listed in ~/.config/opencode/tui.json, the only place
  # opencode reads TUI-half plugins from - opencode.json's `plugin` array feeds
  # the server loader alone, so the plugin's sidebar panel never appears without
  # it. tui.json does NOT get the spec, though: the TUI loader cannot load a
  # module out of the package cache, whose directory name contains
  # `<pkg>@https:`, because Bun splits a module path at the first
  # colon (see the GOAL_TUI_MARKER block). It gets a file:// URL for a
  # colon-free COPY ferry keeps in $XDG_DATA_HOME/ferry/opencode-goal-plugin and
  # refreshes from the cache after the pre-install. Only the full-takeover
  # target gets a tui.json:
  # --config paths outside ~/.config/opencode (the ferry lane profiles) never do.
  # `command.goal` is MERGED in (never taken over) so the plugin's /goal slash
  # command exists; a user's own `goal` and every other command are left alone.
  # Every OTHER key in the
  # file is left exactly as it was, and the whole original is snapshotted to
  # <name>.<UTC>.jsonc first, so a takeover is always reversible.
  # Afterwards the orphaned per-spec cache directories are removed and the plugin
  # is pre-installed through `opencode plugin`, so a broken spec is visible here
  # rather than silently absent at runtime (--keep-cache / --no-install opt out).
  local oc_host="${CLIENT_HOST:-}" oc_port="${CLIENT_PORT:-8090}"
  # v1.22.0: the front door can run litellm behind a master_key. The bearer
  # baked into the generated configs (and sent on the catalogue check) resolves
  # --key > client.json's api_key, else its master_key (boot-loaded as
  # CLIENT_MASTER_KEY, which may hold a v1.39.0 device key) > unset
  # (the legacy 'local' token, so keyless LAN setups are unchanged). The key is
  # only written into files / request headers, never printed.
  local oc_key=""
  # opencode resolves its config from $OPENCODE_CONFIG when that is set, so
  # honour it here too. Writing the hardcoded default on a machine that sets
  # OPENCODE_CONFIG edits a file opencode never reads: the command reports
  # success, and nothing changes.
  local oc_config="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.json}"
  local force_model="" force_small="" force_house="" set_default=1 prefer_local=0 force_write=0 keep_snaps=10
  # tui.json: the TUI half of the goal plugin is loaded from tui.json ONLY -
  # opencode.json's `plugin` array is never read by the TUI plugin loader
  # (packages/opencode/src/config/tui.ts:157-210). "auto" means "mirror the
  # entry when the config we are writing IS the global takeover target".
  local tui_mode="auto" tui_path="${OPENCODE_TUI_CONFIG:-}"
  local keep_cache=0 do_install=1

  while [[ $# -gt 0 ]]; do
    case "$1" in
      --host)         oc_host="$2"; shift 2 ;;
      --port)         oc_port="$2"; shift 2 ;;
      --config)       oc_config="$2"; shift 2 ;;
      --key)          oc_key="$2"; shift 2 ;;
      --model)        force_model="$2"; shift 2 ;;
      --small-model)  force_small="$2"; shift 2 ;;
      --housekeeper)  force_house="$2"; shift 2 ;;
      # --super: the cheapest cloud profile — heavy still drives, super-flash
      # takes every non-driver agent. Set here at parse time so a later
      # --small-model / --housekeeper overrides its respective agent group.
      --super)        force_small="super-flash"; force_house="super-flash"; shift ;;
      --keep)         keep_snaps="$2"; shift 2 ;;
      # Where the TUI half of the goal plugin gets listed. An explicit path is
      # always honoured; --no-tui-config suppresses the mirror entirely.
      --tui-config)   tui_mode="explicit"; tui_path="$2"; shift 2 ;;
      --no-tui-config) tui_mode="off"; tui_path=""; shift ;;
      # Leave ~/.cache/opencode/packages/ alone (see the purge block below).
      --keep-cache)   keep_cache=1; shift ;;
      # Skip the `opencode plugin` pre-install/verify pass after the write.
      --no-install)   do_install=0; shift ;;
      --no-default)   set_default=0; shift ;;
      --local)        prefer_local=1; shift ;;
      # Retained for compatibility: --force used to bypass a refusal to rewrite
      # a commented (JSONC) config. That refusal is gone — the snapshot keeps the
      # original verbatim, comments included — so the flag is now a no-op.
      --force)        force_write=1; shift ;;
      --cloud)        prefer_local=0; shift ;;
      # Install the ~/.zshrc wrappers and nothing else. host-reset.sh calls this
      # once, after writing the profile files the wrappers select between —
      # doing it inside the normal path would re-run it once per config.
      --wrappers)     _ferry_install_host_wrappers; return $? ;;
      *) echo "Unknown option for 'ferry opencode': $1"; exit 1 ;;
    esac
  done

  if [[ -z "$oc_host" ]]; then
    if (( CLIENT_MODE )); then
      # A bootstrapped client whose profile exists but carries no host.
      echo "Error: ~/.config/ferry/client.json has no 'host'. Re-run the client"
      echo "bootstrap, or pass --host <mdns-or-ip> explicitly."
      exit 1
    fi
    # HOST: the proxy is on this very machine, so loopback is the right default.
    # Wiring the host to its own endpoint is the point of running one — every
    # local tool then shares the lanes, the fallback chain, and the observability,
    # and no tool on this box needs its own copy of a provider key.
    oc_host="127.0.0.1"
    echo ">>> No --host and no client profile: this is the HOST, so wiring it to its"
    echo "    own proxy at http://127.0.0.1:$oc_port/v1."
  fi

  # Flag wins over the boot-loaded profile key; both unset keeps the legacy token.
  [[ -z "$oc_key" ]] && oc_key="${CLIENT_MASTER_KEY:-}"

  # The canonical plugin spec lives in ONE place (the Python block below). It is
  # handed back through this scratch file so the pre-install pass cannot drift
  # from the string that was actually written into the config.
  local oc_specfile; oc_specfile="$(mktemp -t ferry-goal-spec)"

  python3 - "$oc_host" "$oc_port" "$oc_config" "$force_model" "$force_small" "$set_default" "$prefer_local" "$force_write" "$keep_snaps" "$force_house" "$oc_key" "$CLIENT_NAME" "$keep_cache" "$tui_mode" "$tui_path" "$oc_specfile" "$do_install" <<'PYEOF'
import datetime, json, os, pathlib, re, subprocess, sys, shutil, tempfile, urllib.parse, urllib.request

host, port, cfg_path, force_model, force_small = sys.argv[1:6]
set_default  = sys.argv[6] == "1"
prefer_local = sys.argv[7] == "1"
force_write  = sys.argv[8] == "1"   # no-op; see the --force note above
keep_snaps   = int(sys.argv[9])
force_house  = sys.argv[10]
oc_key       = sys.argv[11]
client_name  = sys.argv[12]
keep_cache   = sys.argv[13] == "1"
tui_mode     = sys.argv[14]         # auto | explicit | off
tui_path     = sys.argv[15]
spec_out     = sys.argv[16]
# Only so the stale-copy note can say whether this run will refresh the copy.
do_install   = sys.argv[17] == "1"
cfg_path = os.path.expanduser(cfg_path)
base = f"http://{host}:{port}/v1"

SCHEMA = "https://opencode.ai/config.json"
TUI_SCHEMA = "https://opencode.ai/tui.json"

# --- The goal plugin spec, and why it is spelled EXACTLY like this. ---
#
# opencode 1.18.29 has TWO independent defects that make the obvious spellings
# install-to-disk-but-never-load, with nothing in any log:
#
#   1. NO NPM NAME. For a bare `github:owner/repo[#tag]` or a bare tarball URL,
#      npm-package-arg returns no name, so `npa(pkg).name ?? pkg`
#      (packages/core/src/npm.ts:119) yields the WHOLE RAW SPEC as the "name".
#      After a perfectly successful reify, `tree.edgesOut` is empty, so
#      npm.ts:130-134 falls back to resolveEntryPoint(<raw spec>), which cannot
#      resolve, and throws NpmInstallFailedError - with the package fully
#      written to disk. The failure is published as a Session event and never
#      logged (plugin/index.ts:198-201 -> :139-141; the start/missing reporters
#      at :191-192 are no-ops), the entry is dropped (loader.ts:234) and npm
#      plugins are never retried (loader.ts:178). v1.29.4's pin
#      `github:sblattj/OpenCode-goal-plugin#v0.9.1` was dead on arrival, and so
#      was the unpinned spelling before it: the cache directory filled with a
#      complete package that opencode then threw away on every single start.
#   2. GIT PREPARE. Any GIT spec whose package.json declares any of
#      postinstall/build/preinstall/install/prepack/prepare makes pacote's
#      GitFetcher run a "prepare" step (pacote/lib/git.js:160-197) - arborist's
#      `ignoreScripts: true` does NOT suppress it. opencode derives npmBin from
#      `fileURLToPath(new URL("..", import.meta.url))`
#      (packages/core/src/npm-config.ts:10), which inside the bun single-file
#      binary is `/$bunfs/bin/npm-cli.js`; because that ends in `.js`, pacote
#      spawns process.execPath - i.e. opencode ITSELF - with it as argv[1]
#      (pacote/lib/util/npm.js:5-7). The child prints opencode's own help, exits
#      1, and the install dies with "git dep preparation failed". The plugin has
#      declared `build` + `prepack` since v0.9.1, so every git form is poisoned.
#
# On 1.x the one form that installs AND loads is NAME-PREFIXED + REMOTE TARBALL. The
# `name@` prefix gives npa a real name, which fixes both the entrypoint
# resolution and the cache short-circuit (defect 1); a remote tarball is fetched
# by pacote's RemoteFetcher, which never enters the git prepare path at all, so
# it is IMMUNE to defect 2 rather than merely dodging its trigger. Verified end
# to end against opencode 1.18.29, and again for the pro-max v1.1.0 tarball on
# opencode 1.18.34.
#
# THE PLUGIN MOVED. Through v0.11.0 it lived at sblattj/OpenCode-goal-plugin
# (npm name `opencode-goal-plugin`); that repo is gone - the API and the
# tarball URL both 404 - and the plugin continues, renamed, as
# sblattj/opencode-goal-pro-max-complete-plugin (npm name below). Every config
# ferry v1.43.0 or earlier wrote therefore names a spec that can no longer
# install. The old spellings stay RECOGNISED (LEGACY_GOAL_PLUGINS,
# LEGACY_GOAL_PLUGIN_BASES, GOAL_REPO_MARKERS, GOAL_PLUGIN_DIRS) so they get
# migrated or removed; nothing writes them.
GOAL_PLUGIN_PKG = "opencode-goal-pro-max-complete-plugin"
GOAL_PLUGIN_REPO = "sblattj/opencode-goal-pro-max-complete-plugin"
# The npm name the plugin shipped under through v0.11.0 (sblattj/OpenCode-goal-plugin).
OLD_GOAL_PLUGIN_PKG = "opencode-goal-plugin"
# PIN THE REF, and bump it on every release that ships a new plugin version.
# opencode installs a plugin into ~/.cache/opencode/packages/<the spec string>/
# and, if node_modules/<pkg> already exists in that directory, returns
# IMMEDIATELY without refetching - no TTL, no version compare, no eviction
# (packages/core/src/npm.ts:79,125-127). An UNPINNED spec therefore freezes a
# machine at whatever it fetched first: hosts sat on plugin 0.9.0 for weeks
# while the fork's HEAD was 0.9.1. The spec string IS the cache key, so a NEW
# ref means a NEW directory and a guaranteed fresh install. That is why the ref
# is pinned here and why cutting a plugin release means bumping GOAL_PLUGIN_REF.
GOAL_PLUGIN_REF = "v1.5.3"
GOAL_PLUGIN_URL = (f"https://github.com/{GOAL_PLUGIN_REPO}"
                   f"/archive/refs/tags/{GOAL_PLUGIN_REF}.tar.gz")
# Current spec, spelled out for grep:
# opencode-goal-pro-max-complete-plugin@https://github.com/sblattj/opencode-goal-pro-max-complete-plugin/archive/refs/tags/v1.5.3.tar.gz
GOAL_PLUGIN_TARBALL = f"{GOAL_PLUGIN_PKG}@{GOAL_PLUGIN_URL}"
# OpenCode 2 gets the registry spelling of the same pin. `opencode plugin add`
# takes "an npm registry package or Git package specifier" and refuses the
# tarball, so this is the only form that can be pre-installed there (checked on
# 2.2.5). 1.x keeps the tarball: both majors honour npm's min-release-age for a
# registry package, and a new plugin pin would be held back by it.
GOAL_PLUGIN_NPM = f"{GOAL_PLUGIN_PKG}@{GOAL_PLUGIN_REF.lstrip('v')}"


def opencode_major():
    """Major version of the opencode on PATH, or None when it can't be told.

    Asked for, never found out by trying an install form. `--version` creates
    opencode's own directories, so it runs against throwaway ones.
    """
    if not shutil.which("opencode"):
        return None
    tmp = tempfile.mkdtemp(prefix="ferry-oc-version-")
    env = dict(os.environ)
    for kind in ("CONFIG", "DATA", "STATE", "CACHE"):
        env[f"XDG_{kind}_HOME"] = os.path.join(tmp, kind.lower())
    try:
        out = subprocess.run(["opencode", "--version"], env=env, timeout=20,
                             stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, errors="replace").stdout
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    m = re.search(r"(?:^|[\sv])(\d+)\.\d+\.\d+", out)      # "1.19.0", "opencode v2.2.5"
    return int(m.group(1)) if m else None


# An unknown version gets the 1.x spelling, which 2.x still loads from a config.
OPENCODE_2 = set_default and (opencode_major() or 1) >= 2
GOAL_PLUGIN = GOAL_PLUGIN_NPM if OPENCODE_2 else GOAL_PLUGIN_TARBALL
# Kept for MATCHING configs written by older ferries; never written any more.
GOAL_PLUGIN_BASE = f"github:{GOAL_PLUGIN_REPO}"
# The `github:` base every ferry before the rename derived from the OLD repo.
# Spelled out, because GOAL_PLUGIN_BASE now derives from the new one.
LEGACY_GOAL_PLUGIN_BASES = ("github:sblattj/OpenCode-goal-plugin",)
LEGACY_GOAL_PLUGINS = {
    "@prevalentware/opencode-goal-plugin",
    OLD_GOAL_PLUGIN_PKG,
    "willytop8/opencode-goal-plugin",
    "github:willytop8/opencode-goal-plugin",
    "sblattj/opencode-goal-plugin",
    *LEGACY_GOAL_PLUGIN_BASES,
}
# Substrings that identify OUR plugin inside any spec shape a previous ferry (or
# a hand edit) could have written: `github:owner/repo`, `owner/repo#ref`,
# `git+https://github.com/owner/repo.git`, an `archive/refs/tags/*.tar.gz` URL.
# Matched case-insensitively because the old repo was CamelCase and half the
# historic spellings are not. Never applied to a local filesystem path - see
# is_goal_plugin.
GOAL_REPO_MARKERS = ("sblattj/opencode-goal-pro-max-complete-plugin",
                     "sblattj/opencode-goal-plugin",
                     "willytop8/opencode-goal-plugin")
# The package's directory names (new and old), used to recognise a LOCAL PATH
# pointing at the same plugin. opencode accepts a filesystem path as a plugin
# entry; the pro-max plugin's own installer writes a `file://` URL for its local
# install (`~/.local/share/opencode-goal-pro-max-complete-plugin`), a dev
# checkout is named by its `dist/goal-plugin.js`, and Bun cannot resolve a
# PRIVATE repo over `github:`, so a hard fork can only be named by path.
#
# A path that SATISFIES the plugin now wins outright (ensure_goal_plugin): the
# file gets NO remote goal spec at all, and any remote spec already in it is
# removed and its cache directory purged. Until this release ferry kept the
# remote spec next to a fork path, so opencode loaded the plugin twice - and
# after the repo rename the remote half was a dead spec that failed silently on
# every start. Both names stay in the set because a checkout or fork made before
# the rename still sits under the old directory name.
GOAL_PLUGIN_DIRS = (GOAL_PLUGIN_REPO.rsplit("/", 1)[-1].lower(),
                    OLD_GOAL_PLUGIN_PKG)

# --- Why tui.json CANNOT carry the spec, and points at a copy instead. ---
#
# opencode installs a package at
# `~/.cache/opencode/packages/<the spec, verbatim>/node_modules/<pkg>`
# (packages/core/src/npm.ts:43-47,79; sanitize() is a no-op off Windows), so the
# canonical tarball spec's directory literally contains the path component
# `<pkg>@https:` (today `opencode-goal-pro-max-complete-plugin@https:`; through
# v0.11.0 `opencode-goal-plugin@https:`). Bun's runtime plugin runner splits any module
# path at the FIRST colon into `namespace:path`, so a module living under a
# colon-bearing directory never reaches opentui's host-module shim
# (`ensureRuntimePluginSupport`, packages/opencode/src/plugin/tui/runtime.ts:47)
# - the `file`-namespace onLoad hook that shares the host's solid-js/@opentui
# with plugins by rewriting the bundle's bare `import ... from "solid-js"` into
# `opentui:runtime-module:solid-js`. Without that rewrite Bun's native resolver
# takes over and fails: the TUI console prints
# `[tui.plugin] failed to load tui plugin ... Cannot find package 'solid-js'
# from '<cache path>/dist/goal-tui.js'` and the sidebar silently never appears.
# The SERVER half loads from the very same spec without complaint, which is why
# v1.30.1's mirror looked correct and shipped a half-dead plugin.
#
# One factor varied — the SAME bundle, copied byte for byte, listed in tui.json
# as a `file://` URL (bun 1.3.14):
#     /tmp/x/opencode-goal-plugin               loads
#     /tmp/x/pkg@v1/x/opencode-goal-plugin      loads
#     /tmp/x/node_modules/opencode-goal-plugin  loads
#     /tmp/x/https:/x/opencode-goal-plugin      FAILS
#     /tmp/x/a:b/opencode-goal-plugin           FAILS
# A `#` is fatal for the same reason (the shim slices a path at the first `?`
# or `#`), so the pre-v1.30.1 `github:...#ref` cache directories were doubly
# broken. Only a registry spec (`name@1.2.3`) gets a colon-free cache dir.
#
# Hence the split: opencode.json keeps the tarball SPEC (the server half is
# resolved out of the cache, next to the `zod` sibling installed with it), and
# tui.json gets a `file://` URL pointing at a colon-free COPY that ferry owns
# under $XDG_DATA_HOME/ferry/ and refreshes from the cache after the
# pre-install (_ferry_sync_goal_tui_copy).
GOAL_TUI_MARKER = ".ferry-goal-plugin"     # ownership marker inside the copy


def goal_tui_dir():
    """Where ferry keeps its colon-free copy of the installed plugin."""
    base = os.environ.get("XDG_DATA_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "share")
    return os.path.abspath(os.path.join(base, "ferry", "opencode-goal-plugin"))


def goal_tui_spec():
    """The tui.json entry for that copy: file:///Users/.../opencode-goal-plugin."""
    return pathlib.Path(goal_tui_dir()).as_uri()


def tui_dir_unusable():
    """A ':' or '#' in OUR path would hit the very Bun bug we are dodging."""
    d = goal_tui_dir()
    return (":" in d) or ("#" in d)


def local_path_of(raw):
    """`raw` as an absolute filesystem path, or None when it names no path."""
    if not isinstance(raw, str):
        return None
    low = raw.lower()
    if low.startswith("file://"):
        p = raw[len("file://"):]
    elif low.startswith("file:"):
        p = raw[len("file:"):]
    elif raw.startswith(("/", ".", "~")):
        p = raw
    else:
        return None
    return os.path.normpath(os.path.expanduser(urllib.parse.unquote(p)))


def is_managed_tui_entry(entry):
    """Does this entry name FERRY'S managed copy (file:// URL or plain path)?"""
    raw = entry[0] if isinstance(entry, list) and entry else entry
    p = local_path_of(raw)
    return p is not None and p == goal_tui_dir()


def tui_copy_state():
    """None when there is no managed copy; else what the one on disk holds.

    The marker file is BOTH the ownership proof (ferry never deletes a
    directory it did not write) and the record of which spec/ref produced it.
    """
    d = goal_tui_dir()
    marker = os.path.join(d, GOAL_TUI_MARKER)
    if not os.path.isfile(marker):
        return None
    try:
        lines = open(marker).read().splitlines()
    except OSError:
        lines = []
    try:
        version = json.load(open(os.path.join(d, "package.json"))).get("version")
    except Exception:
        version = None
    return {"version": version,
            "spec": lines[0] if lines else "",
            "ok": os.path.exists(os.path.join(d, "dist", "goal-tui.js"))}


# opencode's own `command` config key (top-level), NOT the
# ~/.config/opencode/command/*.md files ferry installs for /fan-out. The goal
# plugin's README requires this entry or its /goal slash command never appears.
GOAL_COMMAND = {
    "description": "Set a session-scoped goal and auto-continue until complete.",
    "template": "$ARGUMENTS",
    "agent": "build",
}

# Every remote spelling of our plugin whose NAME half identifies it outright.
GOAL_NAME_MATCHES = {x.lower() for x in LEGACY_GOAL_PLUGINS}
GOAL_NAME_MATCHES.add(GOAL_PLUGIN_BASE.lower())
GOAL_NAME_MATCHES.add(GOAL_PLUGIN_PKG.lower())


def pkg_name(entry):
    """The npm NAME half of a plugin entry (the raw string when it has none)."""
    if isinstance(entry, list) and entry:      # the ["pkg", {opts}] form
        entry = entry[0]
    if not isinstance(entry, str):
        return None
    # Strip trailing #ref
    if "#" in entry:
        entry = entry.rsplit("#", 1)[0]
    # Split at the FIRST separating "@", never the last: the canonical spec is
    # `opencode-goal-pro-max-complete-plugin@https://...`, and rsplit() would hand back the whole
    # `name@https://github.com/...` string the moment a URL carried an "@" of its
    # own. A leading "@" is an npm SCOPE, not a separator.
    if entry.startswith("@"):
        rest = entry[1:]
        return "@" + rest.split("@", 1)[0] if "@" in rest else entry
    if "@" in entry:
        return entry.split("@", 1)[0]
    return entry


def is_path_entry(entry):
    """A local filesystem path (or file:// URL): somebody's fork, never rewritten."""
    raw = entry[0] if isinstance(entry, list) and entry else entry
    if not isinstance(raw, str):
        return False
    return raw.startswith(("/", ".", "~")) or raw.lower().startswith("file:")


def is_goal_spec(entry):
    """Any REMOTE spelling of our plugin, in every shape ferry ever wrote.

    Covers the bare npm name, the scoped upstream name, `github:owner/repo`
    with or without a `#ref`, the same repo behind a `name@` prefix, a
    `git+https://` URL and an `archive/refs/tags/*.tar.gz` URL. A LOCAL PATH is
    deliberately excluded - opencode accepts a filesystem path, Bun cannot
    resolve a private repo over `github:`, and a hard fork can only be named
    that way, so a path keeps its counts-as-present behaviour untouched.

    The ONE path that is ours anyway is ferry's managed copy (goal_tui_dir()),
    checked BEFORE that exclusion: ferry wrote it, so ferry rewrites it. Every
    other path entry is still somebody's fork and is left alone.
    """
    raw = entry[0] if isinstance(entry, list) and entry else entry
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


def is_user_goal_path(entry):
    """Is this a LOCAL install of the goal plugin that is NOT ferry's copy?

    The pro-max installer's `file://.../opencode-goal-pro-max-complete-plugin`,
    a dev checkout's `.../opencode-goal-pro-max-complete-plugin/dist/goal-plugin.js`,
    or a fork under the pre-rename name `.../opencode-goal-plugin/...`. One of
    GOAL_PLUGIN_DIRS has to be a whole PATH SEGMENT, with or without a file
    extension, so ".../opencode-goal-plugin.js" counts while a neighbouring
    ".../opencode-goal-pro-max-complete-plugin-extras/..." does not. file://
    and file: URLs are normalised by local_path_of() first.
    """
    raw = entry[0] if isinstance(entry, list) and entry else entry
    if not is_path_entry(raw) or is_managed_tui_entry(raw):
        return False
    p = local_path_of(raw)
    if p is None:
        return False
    segs = [s.lower() for s in p.split("/") if s]
    return any(d in segs or d in (os.path.splitext(s)[0] for s in segs)
               for d in GOAL_PLUGIN_DIRS)


def user_goal_is_pinned_pkg(entry):
    """Is this user install the SAME package ferry pins (not a fork)?

    True when the nearest package.json at or above the entry's path (three
    levels at most: a dir, or dist/goal-plugin.js inside one) names
    GOAL_PLUGIN_PKG. The pro-max installer's own directory qualifies, so that
    host still gets the using-the-goal-plugin skill even though ferry wrote no
    spec; a fork under another name, or a path that does not exist, does not.
    """
    raw = entry[0] if isinstance(entry, list) and entry else entry
    p = local_path_of(raw)
    if p is None:
        return False
    d = p if os.path.isdir(p) else os.path.dirname(p)
    for _ in range(3):
        pj = os.path.join(d, "package.json")
        if os.path.isfile(pj):
            try:
                with open(pj) as f:
                    return json.load(f).get("name") == GOAL_PLUGIN_PKG
            except (OSError, ValueError, AttributeError):
                return False
        d = os.path.dirname(d)
    return False


def is_goal_plugin(entry):
    """Does this entry already SATISFY the requirement (upstream or a fork)?"""
    if is_managed_tui_entry(entry):        # ferry's own colon-free copy
        return True
    if is_user_goal_path(entry):           # a local install / fork / checkout
        return True
    name = pkg_name(entry)
    if not isinstance(name, str):
        return False
    # The canonical spec's name half, plus the bare `github:` form an older
    # ferry wrote (pkg_name() has already stripped any trailing #ref).
    return name.lower() in (GOAL_PLUGIN_PKG.lower(), GOAL_PLUGIN_BASE.lower())


def ensure_goal_plugin(plugins, want=None):
    """Migrate every earlier spelling to `want`, dedupe, guarantee one entry.

    Ferry OWNS this entry: any other remote spelling is drift, and rewriting it
    is the only way a working spec (or a new plugin version) ever reaches a
    machine that already has one. Options on a ["pkg", {opts}] tuple survive.

    `want` is the canonical entry FOR THIS FILE, and the two files differ:
    opencode.json always gets GOAL_PLUGIN (the server half resolves out of the
    package cache, beside the `zod` installed with it, and a managed entry found
    there is migrated back to the spec), while tui.json gets the colon-free
    managed copy - see the GOAL_TUI_MARKER block for why.

    A USER'S LOCAL INSTALL WINS (new with the pro-max rename). When the list
    already holds a path / file:// entry that satisfies the plugin and is not
    ferry's managed copy (is_user_goal_path), NOTHING is written: every remote
    goal spec is removed rather than rewritten, ferry's managed-copy entry is
    dropped too, and the user's entry is returned as goal_entry. Before this,
    ferry kept a remote spec next to a fork path, so opencode loaded the plugin
    twice. Removed remote specs - GOAL_PLUGIN included - go into migrated_from
    so their cache directories are purged; the caller keeps GOAL_PLUGIN's
    directory when the OTHER file still uses it.

    Returns (plugins, goal_entry, migrated_from); migrated_from lists the raw
    spec strings this run replaced - i.e. the cache directories nothing
    references any more. On the rewrite path GOAL_PLUGIN is never listed even
    when tui.json moves off it (opencode.json still points at that cache
    directory), and the managed copy never is: it is not a cache directory.
    """
    if want is None:
        want = GOAL_PLUGIN
    if not isinstance(plugins, list):
        plugins = []
    user = next((p for p in plugins if is_user_goal_path(p)), None)
    if user is not None:
        kept, migrated_from = [], []
        for p in plugins:
            if is_goal_spec(p):
                old = p[0] if isinstance(p, list) and p else p
                if not is_managed_tui_entry(old) and old not in migrated_from:
                    migrated_from.append(old)
                continue
            kept.append(p)
        return kept, user, migrated_from
    migrated_from, out = [], []
    for p in plugins:
        if not is_goal_spec(p):
            out.append(p)
            continue
        old = p[0] if isinstance(p, list) and p else p
        if isinstance(p, list) and len(p) > 1:
            out.append([want, p[1]])
        else:
            out.append(want)
        if old not in (want, GOAL_PLUGIN) and not is_managed_tui_entry(old):
            migrated_from.append(old)

    # Deduplicate by package name while preserving order.
    seen, deduped = set(), []
    for p in out:
        name = pkg_name(p)
        key = name.lower() if isinstance(name, str) else None
        if key and key in seen:
            continue
        if key:
            seen.add(key)
        deduped.append(p)

    goal_entry = next((e for e in deduped if is_goal_plugin(e)), None)
    if goal_entry is None:
        deduped.append(want)
        goal_entry = want
    return deduped, goal_entry, migrated_from


def load_jsonc(path, label, rewrite=True):
    """Read a JSON/JSONC config, tolerating comments and trailing commas.

    `rewrite` is False for a file ferry only looks at: nothing is replaced or
    snapshotted then, so the warning below would be untrue.
    """
    if not os.path.exists(path):
        return {}
    raw = open(path).read()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        stripped = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/',
                          lambda m: m.group(1) or '', raw, flags=re.S)
        stripped = re.sub(r',\s*([}\]])', r'\1', stripped)
        try:
            return json.loads(stripped)
        except json.JSONDecodeError as e:
            if not rewrite:
                return {}
            print(f"    WARNING: {label} is unparseable ({e}); starting from a fresh one.")
            print("    The original is preserved verbatim in the snapshot below.")
            return {}


# --- tui.json: the ONLY place the TUI half of a plugin is read from. ---
# opencode.json's `plugin` array feeds the SERVER plugin loader. A module loaded
# with kind:"tui" (the goal plugin's sidebar panel) comes from tui.json /
# tui.jsonc in the global config dir, $OPENCODE_TUI_CONFIG, project tui files,
# or a .opencode directory - packages/opencode/src/config/tui.ts:157-210. Listing
# the spec in opencode.json alone loads the server half and silently nothing else.
def global_opencode_dir():
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.abspath(os.path.join(base, "opencode"))


def tui_target(cfg_path, mode, path):
    """Which tui.json to mirror the plugin entry into, or None for "do not".

    "auto" writes ONLY when the config being written is the global takeover
    target itself. The ferry lane profiles (~/.config/ferry/opencode-*.json) and
    the --profiles-only / --no-opencode client scopes must never bring
    ~/.config/opencode into existence - that ABSENCE is what those scopes mean,
    and lib/ferry-clientbootstrap.test.py asserts it.
    """
    if mode == "off":
        return None
    if mode == "explicit":
        return os.path.expanduser(path) if path else None
    if os.path.abspath(os.path.dirname(os.path.expanduser(cfg_path))) != global_opencode_dir():
        return None
    return os.path.expanduser(path) if path else os.path.join(global_opencode_dir(), "tui.json")


# --- Cache hygiene: opencode NEVER invalidates ~/.cache/opencode/packages. ---
# The per-spec directory is path.join(global.cache, "packages", spec) with
# sanitize() a no-op off Windows, so the raw spec string acts as a PATH - the
# slashes in a tarball URL nest several levels deep, and node's path.join
# collapses the "//" exactly as normpath does (packages/core/src/npm.ts:43-47,79).
# With a name-prefixed spec the install SHORT-CIRCUITS on the mere existence of
# <dir>/node_modules/<name> (npm.ts:125-127) - no TTL, no version compare - so an
# interrupted install leaves an empty directory that is treated as installed
# forever, with no self-heal and no retry (loader.ts:178).
DEAD_CACHE_SPECS = (
    "github:sblattj/OpenCode-goal-plugin#v0.9.1",
    "github:sblattj/OpenCode-goal-plugin",
    "github:sblattj/opencode-goal-plugin",
    "opencode-goal-plugin@latest",
    # The canonical spec of every ferry up to v1.43.0. Its repo is gone, so the
    # directory is dead even when no config names it any more (a hand edit, or
    # the pro-max installer replacing the entry, leaves it behind).
    "opencode-goal-plugin@https://github.com/sblattj/OpenCode-goal-plugin/archive/refs/tags/v0.11.0.tar.gz",
)


def cache_packages_root():
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.abspath(os.path.join(base, "opencode", "packages"))


def cache_dir_for(spec):
    """opencode's per-spec directory for `spec`.

    NORMPATH IS LOAD-BEARING. opencode builds this with node's path.join, which
    COLLAPSES the `//` after `https:`; python's os.path.join does not. So the
    canonical spec lands at
    `<packages>/opencode-goal-pro-max-complete-plugin@https:/github.com/sblattj/opencode-goal-pro-max-complete-plugin/archive/refs/tags/v1.5.3.tar.gz`
    with a SINGLE slash after `https:`, and a path built without normpath points
    at a directory that does not exist - which reads as "nothing to purge" and
    as "the plugin is not installed".
    """
    return os.path.normpath(os.path.join(cache_packages_root(), spec))


def purgeable(spec, path):
    """Refuse to delete anything that is not plainly one of OUR cache dirs.

    Three independent gates, all of which must hold:
      1. the path is strictly under <cache>/opencode/packages/ and walks no `..`;
      2. the SPEC it came from is one of ours (is_goal_spec / the package name);
      3. the package name appears as a PATH COMPONENT under packages/.

    (3) is deliberately not "the LEAF is the package name". A spec's slashes
    become directories, so the tarball form's leaf is a TAG
    (`v1.5.3.tar.gz`) and its first component is `<pkg>@https:`,
    while the pre-v1.30.1 `github:` form's leaf is `OpenCode-goal-plugin#v0.9.1`
    and its first component is `github:sblattj`. A rule anchored to either end
    alone refuses half the directories this exists to clean. `packages/foo`
    matches nothing under any of them.

    "The package name" is BOTH names: neither `opencode-goal-plugin` nor
    `opencode-goal-pro-max-complete-plugin` is a substring of the other, and
    the old name is the one every directory this has to clean carries.
    """
    root = cache_packages_root()
    p = os.path.normpath(path)
    if not p.startswith(root + os.sep):
        return False
    rel = [s for s in os.path.relpath(p, root).split(os.sep) if s]
    if not rel or os.pardir in rel:
        return False
    markers = (GOAL_PLUGIN_PKG.lower(), OLD_GOAL_PLUGIN_PKG.lower())
    if not (is_goal_spec(spec) or any(m in str(spec).lower() for m in markers)):
        return False
    return any(m in seg.lower() for seg in rel for m in markers)


def purge_cache(specs):
    """Remove the per-spec directory of each spec — and ONLY that directory.

    NOT the whole `<pkg>@https:` subtree: every tarball spec of
    this package shares that first component, so wiping it while migrating a
    stale `...v1.0.0.tar.gz` entry would also delete an already-good
    `...v1.5.3.tar.gz` install and leave an offline laptop with nothing. The
    exact per-spec directory is the minimal correct unit; empty scaffolding is
    pruned below.
    """
    removed = []
    root = cache_packages_root()
    for spec in specs:
        d = cache_dir_for(spec)
        if not purgeable(spec, d) or not os.path.isdir(d):
            continue
        shutil.rmtree(d, ignore_errors=True)
        if os.path.exists(d):
            continue
        removed.append(d)
        # Prune the now-empty scaffolding a nested spec left behind
        # (`packages/https:/github.com/...`). rmdir refuses a non-empty
        # directory, so a sibling install stops the walk on its own.
        parent = os.path.dirname(d)
        while parent.startswith(root + os.sep):
            try:
                os.rmdir(parent)
            except OSError:
                break
            parent = os.path.dirname(parent)
    return removed

# opencode 1.18.23 ships SEVEN built-in agents. Verified two ways so a future
# rename gets caught: the published schema's $defs.Config.properties.agent names
# exactly plan/build/general/explore/title/summary/compaction, and the installed
# binary contains each of those strings. `scout` is in NEITHER (0 occurrences in
# the 144MB binary) — ferry pinned it for months and the pin did nothing, because
# an unknown key just lands in `agent`'s additionalProperties and is never read.
DRIVER_AGENTS = ("build", "plan")
EXPLORE_AGENTS = ("explore",)
COMPACTION_AGENTS = ("compaction",)
HOUSE_AGENTS = ("title", "summary")

# --- The fan-out worker, split in two and banded by complexity. ---
# opencode's task tool takes NO model parameter: the driver dispatches by AGENT
# NAME, and each agent is pinned to exactly one lane in this config. The only
# thing the driver sees at dispatch time is the task tool's own description,
# which lists every non-primary agent as "- <name>: <description>" — so the
# complexity band has to live IN the description or the driver has nothing to
# route on. Hence one cheap worker (light) and one capable worker (standard),
# each carrying its band in prose.
#
# `general` is DISABLED rather than deleted. Dropping the key does not remove
# the agent: opencode ships `general` as a built-in, and an unpinned built-in
# reappears inheriting the primary model — i.e. every fan-out task would land
# on the expensive driver lane. `{"disable": true}` is the only way to take it
# off the task tool's menu.
LIGHT_AGENTS = ("light",)
STANDARD_AGENTS = ("standard",)
DISABLED_AGENTS = ("general",)
LIGHT_DESC = "Worker for tasks rated 0-50 of 100 complexity: exploration follow-ups, small fixes, easy implementation, mechanical edits with clear instructions. Full tool access. Default worker; use standard only when the task clearly needs deeper judgment."
STANDARD_DESC = "Worker for tasks rated 51-100 of 100 complexity: multi-file implementation, ambiguous debugging, design judgment. Full tool access. Use light for anything rated 50 or below."

# --- Role lanes plus the selectable medium lane. Never a real model id. ---
# The local lanes cap KV at 131072 (128k) tokens, so a 100k-token prompt plus
# opencode's 32k output reservation tips over into a clean 400 (max_tokens is
# reserved against the KV budget). 8k output keeps prompts up to ~123k
# admissible; a compaction summary never needs 32k anyway.
#
# `modalities` is NOT decoration. opencode gates attachments on it: a custom
# provider's model has capabilities.input.image == false unless its config
# entry says `modalities.input` includes "image" (models.dev knows nothing
# about a ferry lane, so there is no fallback). With the flag false, opencode
# still runs its Read tool on a pasted screenshot — and then REPLACES the image
# with the text `ERROR: Cannot read "x.png" (this model does not support image
# input). Inform the user.` before the request leaves the laptop. The lane
# behind `heavy` reads images fine; the model was told it could not. Measured
# 2026-09-05 (opencode 1.18.29) by capturing the bytes on the wire: without the
# declaration the request carried that ERROR line, with it the request carried
# an image_url part and GPT-6 Astra described the picture. Same for PDF, which
# the front passes as an input_file. The GPU pair stays text-only: the mlx
# servers behind local-orch/local-sub take no image input, and declaring one
# would send bytes they reject instead of the placeholder they now get.
# --- Query the host catalogue; never populate a config FROM it. ---
# The catalogue does NOT advertise the fallback deployments: they route by name
# but are not `public`, so they never appear in /v1/models. Those are reached by
# the ROUTER on overflow, not by a client picking one out of a menu, so they stay
# out of the config.
served = []
served_known = False    # True once the host answered, even with a short list
try:
    # An authed front door rejects a bare catalogue request, which would read
    # as "host down" and wire the lane pair unchecked — so carry the same
    # bearer the generated configs will use. No key => no header (unchanged).
    req = urllib.request.Request(f"{base}/models")
    if oc_key:
        req.add_header("Authorization", "Bearer %s" % oc_key)
    with urllib.request.urlopen(req, timeout=4) as r:
        served = [m.get("id") for m in json.load(r).get("data", []) if m.get("id")]
    # An empty list says nothing about which lanes exist, so it is not an answer.
    served_known = bool(served)
except Exception as e:
    print(f"    (Could not query {base}/models: {e}; wiring the lane pair unchecked)")

# A modern cloud host exposes `medium`, which carries the `standard` worker.
# When that capability is absent, standard joins light and explore on flash.
# When it cannot be checked, a `standard` agent that already has a model is left
# alone (see keep_standard) and only a new one gets flash. Compaction and housekeeping use super-flash. The GPU
# pair deliberately stays exactly as it was — it has only two lanes, so light,
# standard and explore all share local-sub.
if prefer_local:
    driver, light, standard, explore, compaction, house = (
        "local-orch", "local-sub", "local-sub", "local-sub", "local-sub",
        "local-sub")
    limits = {"limit": {"context": 131072, "output": 8192}}
else:
    driver, light, explore, house = "heavy", "flash", "flash", "super-flash"
    standard = "medium" if "medium" in served else "flash"
    compaction = house
    limits = {"modalities": {"input": ["text", "image", "pdf"],
                             "output": ["text"]}}
    # Cloud lanes carry a context limit so opencode's overflow check can fire:
    # it never does when limit.context is 0, which is what a model with no
    # limit resolves to (opencode session/overflow.ts:27). 208000 minus
    # compaction.reserved 8000 gives a 200k compaction threshold. The ferry
    # cloud lanes really have ~1M windows, so this is a policy number, not
    # capacity. `output: 0` is required: opencode 1.19.0 rejects a limit
    # without `output` as ConfigInvalidError, and 0 is what it already
    # resolves to, so the output cap does not change.
    cloud_limit = {"context": 208000, "input": 208000, "output": 0}
    limits["limit"] = cloud_limit
driver = force_model or driver
# --small-model (and therefore --super) moves the whole fan-out together: the
# band split is about which worker the driver PICKS, not about keeping two
# different lanes alive when the operator asked for one.
light = force_small or light
standard = force_small or standard
explore = force_small or explore
compaction = force_house or compaction
house = force_house or house

# --- Validate the selected lanes against the host catalogue. ---
if served:
    # Public selected lanes are checked. A selected lane that also backs
    # title/summary is exempt: some compatible hosts omit it from their public
    # catalogue, and the config must remain usable for their scheduled agents.
    # The same exemption covers local-sub and --super, where all non-driver
    # agents deliberately share that lane.
    missing = [l for l in dict.fromkeys((driver, light, standard, explore,
                                         compaction))
               if l not in served and l != house]
    if missing:
        print(f"    WARNING: host does not serve {', '.join(missing)}.")
        print(f"    Catalogue: {', '.join(served)}")

# --- Snapshot: the whole original, verbatim, before we touch anything. ---
# .jsonc because opencode's schema sets allowComments/allowTrailingCommas, so a
# hand-maintained config legitimately carries comments that json.dump cannot
# round-trip. The snapshot is where they survive.
SNAP_RE_TPL = r"^{stem}\.\d{{8}}T\d{{6}}Z(-\d+)?\.jsonc$"
# v1.39.0 migration: when a device key (fk-…) replaces a master key, the master
# must not survive in the snapshots. It is REDACTED — in the snapshot written
# now and in every earlier snapshot of the same target — never deleted, so the
# snapshots stay useful for everything else.
REDACTED = "<redacted: replaced by ferry device key>"

def replaced_master(old_cfg):
    """The ferry apiKey this run replaces, when that is a master being traded
    for a device key; else ''."""
    if not oc_key.lower().startswith("fk-") or not isinstance(old_cfg, dict):
        return ""
    try:
        old = old_cfg["provider"]["ferry"]["options"]["apiKey"]
    except (KeyError, TypeError):
        return ""
    if (isinstance(old, str) and old and old != "local"
            and not old.lower().startswith("fk-") and old != oc_key):
        return old
    return ""

def redact_file(p, secret):
    try:
        with open(p, "rb") as f:
            data = f.read()
        if secret.encode() in data:
            with open(p, "wb") as f:
                f.write(data.replace(secret.encode(), REDACTED.encode()))
    except OSError:
        pass

def snapshot(path, keep, redact=""):
    if not os.path.exists(path):
        return None
    d = os.path.dirname(path) or "."
    stem = os.path.splitext(os.path.basename(path))[0]
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snap = os.path.join(d, f"{stem}.{ts}.jsonc")
    n = 1
    while os.path.exists(snap):     # two runs inside one second must not collide
        snap = os.path.join(d, f"{stem}.{ts}-{n}.jsonc")
        n += 1
    shutil.copy2(path, snap)
    # Match only OUR snapshots: the timestamp shape, anchored to this stem.
    # A plain "{stem}.*.jsonc" glob would happily delete a user's own
    # opencode.notes.jsonc sitting in the same directory.
    pat = re.compile(SNAP_RE_TPL.format(stem=re.escape(stem)))
    if keep > 0:
        olds = sorted(f for f in os.listdir(d) if pat.match(f))
        for old in olds[:-keep]:
            os.remove(os.path.join(d, old))
    if redact:
        for f in os.listdir(d):
            if pat.match(f):
                redact_file(os.path.join(d, f), redact)
        print("    The replaced master key is redacted in this config's snapshots.")
    return snap

# --- Load whatever is there (JSONC-tolerant). ---
cfg = None
if os.path.exists(cfg_path):
    raw = open(cfg_path).read()
    try:
        cfg = json.loads(raw)
    except json.JSONDecodeError:
        stripped = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/',
                          lambda m: m.group(1) or '', raw, flags=re.S)
        stripped = re.sub(r',\s*([}\]])', r'\1', stripped)
        try:
            cfg = json.loads(stripped)
            print("    (config is JSONC; its comments survive in the snapshot, not in the rewrite)")
        except json.JSONDecodeError as e:
            print(f"    WARNING: existing config is unparseable ({e}); starting from a fresh one.")
            print("    The original is preserved verbatim in the snapshot below.")
            cfg = None

snap = snapshot(cfg_path, keep_snaps, replaced_master(cfg))
if cfg is None:
    cfg = {}
cfg.setdefault("$schema", SCHEMA)

# --- provider.ferry: the WIRING is ours; the picker's contents are not. ---
# npm/options/limits are rewritten every run — that is the drift this command
# exists to end. Two things here are NOT ours, and survive a takeover:
#
#   1. Extra lanes. A host config typically declares local-orch/local-sub too, so
#      the GPU pair is selectable from the picker without a hand edit. Rebuilding
#      `models` wholesale deleted them, and the deletion was invisible: the
#      command still reported success, and the lanes still resolved if you typed
#      one — they were just gone from the menu.
#   2. A hand-written `name` on any lane. It is the label a human reads in the
#      status bar, and /v1/models carries only the lane id, so ferry has no
#      better one to offer: never invented, never overwritten.
#
# A label naming the MODEL behind a lane goes stale by design — the whole point
# of the lane-name contract is that the model swaps host-side without touching a
# client config — so a label should name the lane's ROLE.
prov = cfg.setdefault("provider", {})
prev_ferry = prov.get("ferry") if isinstance(prov.get("ferry"), dict) else {}
prev_models = prev_ferry.get("models") if isinstance(prev_ferry.get("models"), dict) else {}
prev_options = prev_ferry.get("options") if isinstance(prev_ferry.get("options"), dict) else {}

# --- agent: ferry's own pins are ours, everything else is not (issue #9). ---
# Ferry keeps no record of what it wrote, so an install from any older version
# is handled the same way as a new one. It recognises its entries by value, and
# only on the agent names it manages:
#   * a `ferry/...` model is ferry's pin, whatever lane it names, so a pin on a
#     retired lane still updates. A missing model is filled in. A model from any
#     other provider means the agent is someone else's, and it stays whole.
#   * `description` is ferry's when it is missing or starts with WORKER_PREFIX,
#     which every version's text has. Any other text stays.
#   * every other key stays, `permission` above all.
#   * an agent ferry once pinned and opencode never had (RETIRED_AGENTS) is
#     removed when it is still that bare pin. With anything else in it, it is a
#     real custom agent and stays.
WORKER_PREFIX = "Worker for tasks rated "
RETIRED_AGENTS = ("scout",)

def is_ferry_model(value):
    return isinstance(value, str) and value.startswith("ferry/")

def wire_agents(prev, pins):
    """`prev` with ferry's entries brought up to date -> (agents, kept names).

    `pins` maps each agent ferry pins to the entry a new config would get.
    `kept` lists the managed names whose entry belongs to someone else.
    """
    agents = dict(prev) if isinstance(prev, dict) else {}
    kept = []
    for name, want in pins.items():
        old = agents.get(name)
        if not isinstance(old, dict):
            agents[name] = dict(want)
            continue
        desc = old.get("description")
        own_desc = desc is not None and not (
            isinstance(desc, str) and desc.startswith(WORKER_PREFIX))
        if "model" in old and not is_ferry_model(old["model"]):
            kept.append(name)
            continue
        if "model" not in old and "description" in want and own_desc:
            # Not a ferry pin at all: an agent that happens to share the name.
            kept.append(name)
            continue
        new = dict(old)
        new["model"] = want["model"]
        if "description" in want and not own_desc:
            new["description"] = want["description"]
        if "mode" in want:
            new.setdefault("mode", want["mode"])
        agents[name] = new
    # Disabled, not deleted: a deleted key lets opencode's built-in `general`
    # come back on the primary (driver) model.
    for name in DISABLED_AGENTS:
        old = agents.get(name)
        new = dict(old) if isinstance(old, dict) else {}
        had_pin = is_ferry_model(new.get("model"))
        if had_pin:
            del new["model"]        # ferry pinned `general` before disabling it
        if "disable" not in new:
            if not had_pin and any(k in new for k in ("model", "prompt", "description")):
                kept.append(name)   # someone set this agent up to be used
                continue
            new["disable"] = True
        elif new["disable"] is not True:
            kept.append(name)
        agents[name] = new
    for name in RETIRED_AGENTS:
        old = agents.get(name)
        if isinstance(old, dict) and set(old) == {"model"} and is_ferry_model(old["model"]):
            del agents[name]
    return agents, kept

# The lane list could not be read and nobody asked for a lane by name, so there
# is no reason to move a `standard` agent that already has one.
prev_agents = cfg.get("agent") if isinstance(cfg.get("agent"), dict) else {}
keep_standard = []
if set_default and not (prefer_local or force_small or served_known):
    keep_standard = [a for a in STANDARD_AGENTS
                     if isinstance(prev_agents.get(a), dict) and prev_agents[a].get("model")]

# dict.fromkeys: multiple agents can share one lane, and the GPU pair has only
# two lanes, so declaring one model entry per agent would create duplicates.
models = {}
# `medium` is a cloud capability tier. Declare it when the host offers it so it
# appears in opencode's model picker and can serve the `standard` worker. Its
# resolved backend varies by fleet: domestic
# Terra accepts attachments, while international GLM-5.3 is text-only. A single
# opencode provider entry cannot vary modalities with X-Ferry-Fleet, so omit the
# declaration and preserve the safe text-only baseline across every fleet.
declared_lanes = (driver, light, standard, explore, compaction, house)
# Do not advertise a lane a pre-medium host does not serve. Explicit use still
# adds it through the selected agent lanes above, allowing a caller to request the
# new lane deliberately and receive the normal catalogue warning if absent.
if not prefer_local and "medium" in served:
    declared_lanes += ("medium",)
for lane in dict.fromkeys(declared_lanes):
    if lane == "medium" and not prefer_local:
        # No modalities (fleet variance, above), but it still gets the limit.
        spec = {"limit": dict(cloud_limit)}
    else:
        spec = dict(limits)
        if "limit" in spec:
            spec["limit"] = dict(spec["limit"])
    prev_name = (prev_models.get(lane) or {}).get("name")
    if isinstance(prev_name, str) and prev_name:
        spec["name"] = prev_name
    models[lane] = spec
for lane, spec in prev_models.items():
    if lane not in models and isinstance(spec, dict):
        models[lane] = spec
# A `standard` pin left alone must still name a declared lane.
for a in keep_standard:
    if prev_agents[a]["model"] == "ferry/medium" and "medium" not in models:
        models["medium"] = {"limit": dict(cloud_limit)}
extra_lanes = [l for l in models if l not in declared_lanes]

# Only baseURL/apiKey/headers are ours; every other options key a user
# hand-added (or a previous run wrote) survives untouched.
options = dict(prev_options)
# The bearer the front door expects: the master key when one is configured
# (client.json / --key), else the legacy 'local' placeholder.
options["baseURL"] = base
options["apiKey"] = oc_key or "local"
# Fleet identity, rewritten fresh every run - see front/ferry_front.py's
# resolver (docs/superpowers/specs/2026-09-04-fleets-design.md §4/§6).
# "{env:FERRY_FLEET}" is opencode's OWN env-substitution syntax; ferry must
# never resolve it, so a one-shot `FERRY_FLEET=international opencode-super`
# is read at opencode's load time, not at config-write time.
options["headers"] = {
    "X-Ferry-Client": client_name,
    "X-Ferry-Fleet": "{env:FERRY_FLEET}",
}

prov["ferry"] = {
    "npm": "@ai-sdk/openai-compatible",
    # Regenerated, not preserved: this one is DERIVED from --host, and a name
    # carried over from a previous host would label the picker with a box the
    # baseURL no longer points at.
    "name": f"Ferry ({host})",
    "options": options,
    "models": models,
}

# Raw spec strings this run rewrote, in the config AND in tui.json: those are
# the ~/.cache/opencode/packages directories nothing references any more.
migrated_from = []
goal_entry = None
# The raw path/file:// entry when a user's own local install of the plugin
# satisfies opencode.json; None when ferry's spec is the one in play.
user_goal = None
tui_file = None
tui_snap = None

if set_default:
    # --- The takeover: two keys replaced, the shared ones merged. ---
    # An existing permission is someone's choice (or an earlier run's "allow"),
    # so it stays. The bare enum "ask" | "allow" | "deny" is valid per schema.
    if cfg.get("permission") is None:
        cfg["permission"] = "allow"
    cfg["model"] = f"ferry/{driver}"
    # small_model follows the title/summary HOUSEKEEPER, not the fan-out workers. opencode's own schema
    # describes it as "small model to use for tasks like title generation", which
    # is the housekeeping role exactly; leaving it on light/standard/explore would send
    # every small task opencode has not got a named agent for to a fan-out lane.
    cfg["small_model"] = f"ferry/{house}"

    pins = {a: {"model": f"ferry/{driver}"} for a in DRIVER_AGENTS}
    pins.update({a: {"description": LIGHT_DESC, "mode": "subagent",
                     "model": f"ferry/{light}"} for a in LIGHT_AGENTS})
    pins.update({a: {"description": STANDARD_DESC, "mode": "subagent",
                     "model": f"ferry/{standard}"} for a in STANDARD_AGENTS
                 if a not in keep_standard})
    pins.update({a: {"model": f"ferry/{explore}"} for a in EXPLORE_AGENTS})
    pins.update({a: {"model": f"ferry/{compaction}"} for a in COMPACTION_AGENTS})
    pins.update({a: {"model": f"ferry/{house}"} for a in HOUSE_AGENTS})
    cfg["agent"], kept_agents = wire_agents(cfg.get("agent"), pins)

    # Additive — a plugin list belongs to the user; we only ensure ours is in it.
    # Every earlier spelling of OUR entry is rewritten to the canonical spec (see
    # ensure_goal_plugin and the GOAL_PLUGIN comment block: the forms ferry wrote
    # before v1.30.1 install to disk and are then silently discarded). A user's
    # LOCAL install of the plugin (is_user_goal_path) wins outright: no remote
    # spec is written and any present is removed - see ensure_goal_plugin.
    plugins, goal_entry, migrated = ensure_goal_plugin(cfg.get("plugin"))
    cfg["plugin"] = plugins
    migrated_from.extend(migrated)
    if is_user_goal_path(goal_entry):
        user_goal = goal_entry[0] if isinstance(goal_entry, list) else goal_entry

    # MERGE, never take over: the plugin's /goal slash command needs a
    # top-level `command.goal` entry or it never appears in opencode. Only the
    # `goal` key is ours, and only when it is absent - a user who customised it
    # keeps their version verbatim, and no other command is touched.
    commands = cfg.get("command")
    if not isinstance(commands, dict):
        commands = {}
    if "goal" not in commands:
        commands["goal"] = dict(GOAL_COMMAND)
    cfg["command"] = commands

os.makedirs(os.path.dirname(cfg_path) or ".", exist_ok=True)
with open(cfg_path, "w") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")

# --- Mirror the plugin entry into tui.json (the sidebar half). ---
# Same migration, same dedupe, same snapshot policy as opencode.json; every
# other key in the file is left exactly as it was. The ENTRY differs, though:
# the TUI loader cannot load a module out of the colon-bearing package cache
# (see the GOAL_TUI_MARKER block), so tui.json names ferry's colon-free copy.
tui_state = tui_copy_state()
tui_copy_ready = bool(tui_state and tui_state["ok"]) and not tui_dir_unusable()
raw_goal = goal_entry[0] if isinstance(goal_entry, list) and goal_entry else goal_entry
if isinstance(raw_goal, str) and is_path_entry(raw_goal) and not is_managed_tui_entry(raw_goal):
    # A user's own fork: whatever satisfies the server half satisfies the TUI
    # half, and ferry has no copy of a fork to point at.
    tui_want = raw_goal
elif tui_copy_ready:
    tui_want = goal_tui_spec()
else:
    # BOOTSTRAP form: nothing is installed yet, so there is nothing to copy.
    # _ferry_sync_goal_tui_copy replaces this with the file:// URL later in
    # this same run, right after the pre-install populates the cache.
    tui_want = GOAL_PLUGIN
if set_default:
    tui_file = tui_target(cfg_path, tui_mode, tui_path)
if tui_file:
    tui_cfg = load_jsonc(tui_file, tui_file)
    if not isinstance(tui_cfg, dict):
        tui_cfg = {}
    tui_snap = snapshot(tui_file, keep_snaps)
    tui_plugins, _tui_entry, tui_migrated = ensure_goal_plugin(tui_cfg.get("plugin"), tui_want)
    migrated_from.extend(tui_migrated)
    tui_cfg.setdefault("$schema", TUI_SCHEMA)
    tui_cfg["plugin"] = tui_plugins
    os.makedirs(os.path.dirname(tui_file) or ".", exist_ok=True)
    with open(tui_file, "w") as f:
        json.dump(tui_cfg, f, indent=2)
        f.write("\n")

# --- Purge the cache directories this run just orphaned. ---
purged = []
if set_default and not keep_cache:
    # A user install in tui.json removes GOAL_PLUGIN from THAT file only; when
    # opencode.json still names the spec, its cache directory is live.
    if raw_goal == GOAL_PLUGIN:
        migrated_from = [s for s in migrated_from if s != GOAL_PLUGIN]
    specs = list(dict.fromkeys(list(migrated_from) + list(DEAD_CACHE_SPECS)))
    purged = purge_cache(specs)
    # The canonical directory is kept when it holds a real install and removed
    # only when it does NOT: an interrupted install leaves an empty
    # node_modules/<name> that opencode's existence-only short-circuit then
    # treats as installed forever.
    canon = cache_dir_for(GOAL_PLUGIN)
    if os.path.isdir(canon) and not os.path.exists(
            os.path.join(canon, "node_modules", GOAL_PLUGIN_PKG, "package.json")):
        purged += purge_cache([GOAL_PLUGIN])

# Hand the canonical spec to the pre-install pass, but only when ferry's own
# entry is the one in play: a user's local install (user_goal) must trigger
# neither an upstream install nor a refresh of ferry's managed TUI copy, and an
# empty spec file skips both, plus the goal skill.
# Lines 4-7 are for _ferry_sync_goal_tui_copy, which runs after the install and
# needs to know which tui.json was written (empty when none was), where the
# managed copy lives, opencode's cache directory for the spec, and whether that
# managed path is usable at all. Line 9 is the install form (add | global).
if set_default and goal_entry == GOAL_PLUGIN and spec_out:
    # 2.x keeps its packages under npm/, see _ferry_goal_cache_root.
    goal_cache_dir = (os.path.join(os.path.dirname(cache_packages_root()), "npm", GOAL_PLUGIN)
                      if OPENCODE_2 else cache_dir_for(GOAL_PLUGIN))
    with open(spec_out, "w") as f:
        f.write(f"{GOAL_PLUGIN}\n{GOAL_PLUGIN_REF}\n{GOAL_PLUGIN_PKG}\n"
                f"{tui_file or ''}\n{goal_tui_dir()}\n{goal_cache_dir}\n"
                f"{'1' if tui_dir_unusable() else '0'}\n"
                f"\n{'add' if OPENCODE_2 else 'global'}\n")
elif set_default and user_goal and spec_out and user_goal_is_pinned_pkg(user_goal):
    # The user's local install IS the pinned package (the pro-max installer's
    # copy), so the doctrine still applies: line 8 asks for the skill alone,
    # with line 1 empty so nothing is pre-installed or synced.
    with open(spec_out, "w") as f:
        f.write("\n" * 7 + "skill\n")

print(f"    Wired opencode -> {base}")
print(f"    Provider: ferry   Lanes: {driver} (driver), {light} (light), {'unchanged' if keep_standard else standard} (standard), {explore} (explore), {compaction} (compaction), {house} (title/summary)")
if extra_lanes:
    print(f"    Kept in picker: {', '.join(extra_lanes)} (declared in the config, not pinned by ferry)")
if set_default:
    perm = cfg["permission"]
    perm = perm if isinstance(perm, str) else "custom rules"
    print(f"    model={cfg['model']}  small_model={cfg['small_model']}  permission={perm}"
          + ("" if perm == "allow" else " (kept)"))
    # Only what this run wrote: a kept agent must not be reported as pinned.
    by_lane = {}
    for a in pins:
        if a not in kept_agents:
            by_lane.setdefault(cfg["agent"][a]["model"], []).append(a)
    label = "Agents pinned:"
    for lane, names in by_lane.items():
        print(f"    {label:<15} {'/'.join(names)} -> {lane}")
        label = ""
    off = [a for a in DISABLED_AGENTS if a not in kept_agents]
    if off:
        print(f"    {label:<15} {'/'.join(off)} -> disabled")
    if kept_agents:
        print(f"    Agents kept:    {', '.join(kept_agents)} (not ferry's entry, left as it was)")
    for a in keep_standard:
        print(f"    Agents kept:    {a} stays on {prev_agents[a]['model']} (the lane list could not be read)")
    others = [a for a in cfg["agent"] if a not in pins and a not in DISABLED_AGENTS
              and a not in keep_standard]
    if others:
        print(f"    Other agents:   {', '.join(others)} (untouched)")
    # Report the entry that actually SATISFIES the requirement, not the package
    # we would have added. Printing GOAL_PLUGIN unconditionally claimed an
    # install that never happened whenever a local fork was already present.
    label = goal_entry[0] if isinstance(goal_entry, list) and goal_entry else goal_entry
    # What tui.json now names, spelled out: the file:// copy is the only form
    # whose TUI half actually loads, so "written" is not enough to tell a good
    # run from one that only wired the server half.
    if not tui_file:
        tui_note = "skipped"
    elif tui_want == GOAL_PLUGIN:
        tui_note = "spec, TUI copy pending install"
    else:
        tui_note = tui_want
    if user_goal:
        # The local-install rule: nothing remote was written, nothing will be
        # pre-installed or copied, and ferry's managed copy is not in play.
        print(f"    Plugin: provided by {user_goal}  (local install; /goal command wired; tui.json: {tui_note})")
        print(f"                    (no remote spec written, upstream not added, nothing pre-installed)")
    else:
        print(f"    Plugin: {label}  (/goal command wired; tui.json: {tui_note})")
        if label != GOAL_PLUGIN:
            print(f"                    (counts as {GOAL_PLUGIN}; upstream not added)")
    # Both notes below are about ferry's managed copy, which a user install
    # takes out of play.
    copy_in_play = tui_file and not user_goal
    if copy_in_play and tui_dir_unusable():
        print(f"    WARNING: {goal_tui_dir()} contains ':' or '#'. Bun splits a module")
        print("             path at the first colon, so opencode's TUI loader cannot load a")
        print("             plugin from there; tui.json keeps the spec and the sidebar half")
        print("             will not appear. Set XDG_DATA_HOME to a path without ':' or '#'.")
    elif copy_in_play and tui_state and (pkg_name(tui_state["spec"]) != GOAL_PLUGIN_PKG
                                     or tui_state["version"] != GOAL_PLUGIN_REF.lstrip("v")):
        stale = f"    TUI plugin: copy holds {tui_state['version']}, expected {GOAL_PLUGIN_REF.lstrip('v')}"
        print(stale + ("; refreshed after the install below" if do_install
                       else "; rerun without --no-install"))
    # OpenCode 2 keeps terminal plugins in cli.json. It copies tui.json into it
    # once, on the first start without a cli.json, and never reads it again.
    cli_file = os.path.join(os.path.dirname(tui_file), "cli.json") if tui_file else ""
    if OPENCODE_2 and not user_goal and os.path.exists(cli_file):
        cli_cfg = load_jsonc(cli_file, cli_file, rewrite=False)
        cli_plugins = cli_cfg.get("plugins") if isinstance(cli_cfg, dict) else None
        cli_goal = [p for p in (cli_plugins if isinstance(cli_plugins, list) else [])
                    if is_goal_plugin(p)]
        # A tarball entry is cached under a path with a colon in it, where the
        # panel's "solid-js" import fails. Ferry <= v1.56.1 left one in tui.json.
        cli_dead = [p[0] if isinstance(p, list) else p for p in cli_goal
                    if not is_managed_tui_entry(p) and not is_user_goal_path(p)]
        cli_dead = [p for p in cli_dead if ":" in p]
        if len(cli_dead) == len(cli_goal):
            print(f"    NOTE: OpenCode 2 reads terminal plugins from {cli_file}.")
            if cli_dead:
                print("          Its goal plugin entry is a URL form, so the sidebar panel will not load.")
                print(f'          Replace "{cli_dead[0]}"')
                print(f'          with "{goal_tui_spec()}" there. /goal itself is not affected.')
            else:
                print("          It doesn't list the goal plugin, so the sidebar panel will not load.")
                print(f'          Add "{goal_tui_spec()}" to "plugins" there. /goal itself is not affected.')
    for d in purged:
        print(f"    Cache purged:   {d}")
else:
    print("    --no-default: provider wired; permission/model/agent left alone.")
if snap:
    print(f"    Snapshot:       {snap}")
if tui_snap:
    print(f"    Snapshot:       {tui_snap}")
print(f"    Config written: {cfg_path}")
if tui_file:
    print(f"    TUI config:     {tui_file}")
PYEOF

  # --- Pre-install the plugin through the production loader. ---
  # The block above only WROTE a spec. Nothing installs it until opencode next
  # starts, and if the install fails there it fails silently forever (see
  # _ferry_preinstall_goal_plugin). Doing it here is what turns "the config
  # looks right" into "the plugin is on disk and loadable".
  local goal_spec="" goal_ref="" goal_pkg=""
  local goal_tui_file="" goal_tui_dir="" goal_cache_dir="" goal_tui_bad="0" goal_skill_only="" goal_form=""
  if [[ -s "$oc_specfile" ]]; then
    goal_spec="$(sed -n 1p "$oc_specfile")"
    goal_ref="$(sed -n 2p "$oc_specfile")"
    goal_pkg="$(sed -n 3p "$oc_specfile")"
    goal_tui_file="$(sed -n 4p "$oc_specfile")"
    goal_tui_dir="$(sed -n 5p "$oc_specfile")"
    goal_cache_dir="$(sed -n 6p "$oc_specfile")"
    goal_tui_bad="$(sed -n 7p "$oc_specfile")"
    goal_skill_only="$(sed -n 8p "$oc_specfile")"
    goal_form="$(sed -n 9p "$oc_specfile")"
  fi
  rm -f "$oc_specfile"

  # The doctrine for the plugin this run just wired. Gated on $goal_spec for the
  # same reason the pre-install below is: a non-empty spec means "this run wrote
  # a real config AND ferry's own goal entry is the one in play" — --no-default
  # and a pre-existing local fork both leave it empty, and neither should get a
  # skill describing wiring ferry did not do. Deliberately NOT gated on
  # (( do_install )): copying one file out of the checkout is local work, while
  # --no-install is about skipping the network fetch of the plugin package.
  # The one exception is a local install of the pinned package itself (line 8
  # = "skill"): ferry wrote no spec, but the doctrine describes that plugin.
  [[ -n "$goal_spec" || "$goal_skill_only" == skill ]] && _ferry_install_goal_skill

  if (( do_install )) && [[ -n "$goal_spec" ]]; then
    if command -v opencode >/dev/null 2>&1; then
      _ferry_preinstall_goal_plugin "$goal_spec" "$goal_ref" "$goal_pkg" \
        "$goal_cache_dir" "$goal_form"
      # Runs after the pre-install whether or not it warned: the sync re-checks
      # the cache for itself, and the TUI half is worthless until the copy
      # exists. It is what turns the bootstrap spec in tui.json into a file://
      # entry the TUI loader can actually load. Skipped only when the managed
      # path is itself unloadable (a ':' or '#' in $XDG_DATA_HOME) — the python
      # block above has already reported that, and the copy would be useless.
      if [[ "$goal_tui_bad" != "1" ]]; then
        _ferry_sync_goal_tui_copy "$goal_spec" "$goal_ref" "$goal_pkg" \
          "$goal_tui_file" "$goal_tui_dir" \
          "$(_ferry_goal_cache_root "$goal_cache_dir" "$goal_pkg")"
      fi
    else
      echo "    Plugin:  opencode is not on PATH; skipping the pre-install."
      echo "             It will be fetched the first time opencode starts."
    fi
  fi
  return 0
}

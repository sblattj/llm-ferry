# ----------------- FORWARDER -----------------
# `ferry forwarder` (issue #14): a localhost relay for macOS clients that Local
# Network privacy blocks from the host.
#
# macOS asks before an app talks to the LAN. A process with no app to answer for
# it (a CLI started by launchd, or under a tmux server launchd started) can be
# denied with no prompt at all: bun, node, opencode and Claude Code then fail
# with EHOSTUNREACH / FailedToOpenSocket, while Apple's own /usr/bin/curl and
# /usr/bin/perl still get through. Loopback is not covered by the check.
#
# `ferry forwarder install` writes a per-user LaunchAgent that runs Apple's
# /usr/bin/perl with a small TCP relay: 127.0.0.1:<port> -> the host:port in
# client.json. The relay resolves the host name on every connection (a DHCP
# change or a .local name keeps working) and copies bytes unchanged both ways,
# so streaming responses pass through. `ferry opencode` / `ferry claude` then
# point at 127.0.0.1 whenever the relay forwards to the same host and answers
# (see _ferry_forwarder_for), and `ferry status` / `ferry forwarder detect`
# tell a Local Network block apart from a host that is simply down.
#
# Test seams (same as autostart): FERRY_LAUNCHCTL replaces launchctl,
# FERRY_LAUNCHAGENTS_DIR the LaunchAgents dir, and FERRY_LOCALNET_PROBE the
# non-Apple probe (a command; env FERRY_PROBE_HOST/FERRY_PROBE_PORT; exit 0 =
# reached the host). FERRY_FORWARDER_LISTEN changes install's default --listen
# (bootstrap has no flag for it; a test whose gateway is itself on loopback
# needs a different port).

FERRY_FORWARDER_LABEL="com.llm-ferry.forwarder"

_ferry_forwarder_usage() {
  cat <<'USAGE'
Usage: ferry forwarder install [--listen 127.0.0.1:PORT] [--target HOST:PORT] [--dry-run] [--quiet]
       ferry forwarder uninstall
       ferry forwarder status
       ferry forwarder detect

  [Client, macOS] A launchd job (Apple's /usr/bin/perl) that relays 127.0.0.1:PORT
  to the host, for tools that macOS Local Network privacy blocks from the LAN.
  install    write and load the LaunchAgent, then check /v1/models through it.
             --target defaults to client.json's host:port, --listen to
             127.0.0.1:<that port>. Then re-wire: ferry update
  uninstall  stop it and remove the plist and the relay script
  status     installed / loaded / relay / answering, and the log tail
  detect     is Local Network privacy blocking this machine from the host?
             exit 0 no, 3 yes (install the forwarder), 4 the host is not
             reachable at all (not a privacy block)
USAGE
}

_ferry_forwarder_plist_path() {
  print -r -- "${FERRY_LAUNCHAGENTS_DIR:-$HOME/Library/LaunchAgents}/${FERRY_FORWARDER_LABEL}.plist"
}
_ferry_forwarder_script_path() { print -r -- "$HOME/.config/ferry/forwarder/ferry-forwarder.pl"; }
_ferry_forwarder_log_path()    { print -r -- "$HOME/.config/ferry/forwarder.log"; }

# The relay. Apple's /usr/bin/perl, core modules only, one forked child per
# connection. Quoted heredoc: nothing in it is expanded by zsh.
_ferry_forwarder_perl() {
  cat <<'PERL'
#!/usr/bin/perl
# ferry-forwarder: a plain TCP relay, LISTEN -> TARGET, one forked child per connection.
#   /usr/bin/perl ferry-forwarder.pl <listen-host:port> <target-host:port>
# Written by `ferry forwarder install` (llm-ferry). Lets tools that macOS Local
# Network privacy blocks reach the ferry host through loopback. The target name
# is resolved on every connection; bytes are copied unchanged in both directions.
# Logs one line per connection error to stderr, never request bodies.
use strict;
use warnings;
use IO::Socket::INET;
use IO::Select;
use Socket qw(inet_aton inet_ntoa);
use POSIX ();

my ($listen, $target) = @ARGV;
die "usage: $0 <listen-host:port> <target-host:port>\n"
  unless defined $target && $listen =~ /^[\w.\-]+:\d+$/ && $target =~ /^[\w.\-]+:\d+$/;

$SIG{CHLD} = sub { local ($!, $?); 1 while waitpid(-1, POSIX::WNOHANG()) > 0 };
$SIG{PIPE} = 'IGNORE';
$SIG{TERM} = sub { kill 'TERM', -$$ if getpgrp() == $$; POSIX::_exit(0) };

my ($srv_port) = $listen =~ /:(\d+)$/;
my $srv = IO::Socket::INET->new(LocalAddr => $listen, Listen => 64, ReuseAddr => 1, Proto => 'tcp')
  or die "ferry-forwarder: cannot listen on $listen: $!\n";
printf STDERR "ferry-forwarder: pid %d listening on %s -> %s\n", $$, $listen, $target;

while (1) {
  my $c = $srv->accept;
  unless ($c) {
    next if $!{EINTR};
    die "ferry-forwarder: accept failed: $!\n" if $!{EBADF} || $!{EINVAL};
    warn "ferry-forwarder: accept failed: $!\n";   # ECONNABORTED, EMFILE, ...: keep serving
    select(undef, undef, undef, 0.5) if $!{EMFILE} || $!{ENFILE};
    next;
  }
  my $pid = fork;
  if (!defined $pid) { warn "ferry-forwarder: fork failed: $!\n"; close $c; next }
  if ($pid) { close $c; next }

  # child
  $SIG{TERM} = 'DEFAULT';
  close $srv;
  # A target that resolves to this relay's own address would dial itself, and
  # every hop would fork the next. Refuse before connecting, so the chain ends here.
  my ($thost, $tport) = $target =~ /^(.*):(\d+)$/;
  my $tip = inet_aton($thost);
  $tip = inet_ntoa($tip) if defined $tip;
  if (defined $tip && ($tip =~ /^127\./ || $tip eq '0.0.0.0') && $tport == $srv_port) {
    warn "ferry-forwarder: $target is this relay itself; refusing\n"; close $c; POSIX::_exit(1)
  }
  my $u = IO::Socket::INET->new(PeerAddr => $target, Proto => 'tcp', Timeout => 10);
  unless ($u) { warn "ferry-forwarder: connect $target failed: $!\n"; close $c; POSIX::_exit(1) }
  my $sel = IO::Select->new($c, $u);
  my %peer = ($c => $u, $u => $c);
  my $open = 2;
  LOOP: while ($open) {
    for my $fh ($sel->can_read) {
      my $n = sysread($fh, my $buf, 65536);
      if (!$n) {                                   # EOF or error: half-close toward the peer
        $sel->remove($fh); $open--;
        shutdown($peer{$fh}, 1);
        last LOOP unless defined $n;
        next;
      }
      my $off = 0;
      while ($off < $n) {
        my $w = syswrite($peer{$fh}, $buf, $n - $off, $off);
        last LOOP unless defined $w;
        $off += $w;
      }
    }
  }
  close $c; close $u;
  POSIX::_exit(0);
}
PERL
}

# "LISTEN TARGET" from the installed plist, or nothing (no plist, not ours, bad).
_ferry_forwarder_read_plist() {
  local plist; plist="$(_ferry_forwarder_plist_path)"
  [[ -f "$plist" ]] || return 0
  python3 - "$plist" "$FERRY_FORWARDER_LABEL" <<'PY' 2>/dev/null || true
import plistlib, sys
try:
    d = plistlib.load(open(sys.argv[1], "rb"))
    pa = d.get("ProgramArguments") or []
    if d.get("Label") == sys.argv[2] and len(pa) >= 4:
        print(pa[2], pa[3])
except Exception:
    pass
PY
}

# 0 when http://<hostport>/v1/models answers (2xx, or 401 behind a key).
_ferry_forwarder_answers() {
  local code
  code="$(curl -sS -m "${2:-3}" -o /dev/null -w '%{http_code}' "http://$1/v1/models" 2>/dev/null)" || code=""
  [[ "$code" == 2* || "$code" == 401 ]]
}

# Print the forwarder's listen address when it relays to <host> <port> and
# answers; print nothing otherwise. Never fails. Reads only the plist file and
# a loopback probe, never launchctl, so it is safe on every wiring path.
_ferry_forwarder_for() {
  local host="${1:l}" port="$2" pair listen target
  pair="$(_ferry_forwarder_read_plist)"
  [[ -n "$pair" ]] || return 0
  listen="${pair%% *}"; target="${pair#* }"
  [[ "${target:l}" == "$host:$port" ]] || return 0
  _ferry_forwarder_answers "$listen" 2 || return 0
  print -r -- "$listen"
}

# The non-Apple probe: can a runtime that Local Network privacy DOES police
# open a TCP connection to <host> <port>? rc 0 yes, 1 no, 2 nothing to test with.
_ferry_localnet_probe() {
  local host="$1" port="$2" bin p rc=0
  if [[ -n "${FERRY_LOCALNET_PROBE:-}" ]]; then
    FERRY_PROBE_HOST="$host" FERRY_PROBE_PORT="$port" "$FERRY_LOCALNET_PROBE" >/dev/null 2>&1 || rc=$?
    (( rc == 0 )) && return 0 || return 1
  fi
  local js='const s=require("net").connect({host:process.env.FERRY_PROBE_HOST,port:+process.env.FERRY_PROBE_PORT});s.setTimeout(3000,()=>process.exit(1));s.on("connect",()=>process.exit(0));s.on("error",()=>process.exit(1));'
  for bin in bun node python3; do
    p="$(command -v "$bin" 2>/dev/null)" || continue
    [[ "$p" == /* ]] || continue
    # Apple's own binaries get through, so they prove nothing.
    case "${p:A}" in /usr/bin/*|/bin/*|/System/*|/Library/Developer/*|/Applications/Xcode*) continue ;; esac
    rc=0
    if [[ "$bin" == python3 ]]; then
      FERRY_PROBE_HOST="$host" FERRY_PROBE_PORT="$port" "$p" -c 'import os,socket; socket.create_connection((os.environ["FERRY_PROBE_HOST"], int(os.environ["FERRY_PROBE_PORT"])), 3).close()' >/dev/null 2>&1 || rc=$?
    else
      FERRY_PROBE_HOST="$host" FERRY_PROBE_PORT="$port" "$p" -e "$js" >/dev/null 2>&1 || rc=$?
    fi
    (( rc == 0 )) && return 0 || return 1
  done
  return 2
}

# Diagnose this machine against <host> <port>. Sets _FERRY_LN_MSG (lines to
# print) and returns 0 fine, 3 Local Network block, 4 host unreachable.
_ferry_localnet_diagnose() {
  local host="$1" port="$2" prc=0
  _FERRY_LN_MSG=""
  if [[ "$(uname -s)" != "Darwin" ]]; then
    _FERRY_LN_MSG="Local Network privacy: not macOS, nothing to check"
    return 0
  fi
  if ! _ferry_forwarder_answers "$host:$port" 3; then
    _FERRY_LN_MSG="the host does not answer at http://$host:$port even for curl: the host is down or off this network (not a Local Network privacy block)"
    return 4
  fi
  _ferry_localnet_probe "$host" "$port" || prc=$?
  case $prc in
    0) _FERRY_LN_MSG="Local Network privacy: not blocking this shell (curl and a non-Apple runtime both reach the host)"
       _FERRY_LN_MSG+=$'\n'"  Tools started by launchd or a tmux server can still be blocked; if they fail with EHOSTUNREACH, run: ferry forwarder install"
       return 0 ;;
    2) _FERRY_LN_MSG="Local Network privacy: no non-Apple runtime (bun, node, python3) here to test with"
       return 0 ;;
  esac
  _FERRY_LN_MSG="Local Network privacy is blocking non-Apple apps (bun, node, opencode, claude) from http://$host:$port; curl gets through."
  _FERRY_LN_MSG+=$'\n'"  Fix: ferry forwarder install   (a localhost relay run by Apple's perl), then: ferry update"
  return 3
}

cmd_forwarder() {
  local sub="${1:-}"
  [[ $# -gt 0 ]] && shift
  case "$sub" in
    install)   _ferry_forwarder_install "$@" ;;
    uninstall) _ferry_forwarder_uninstall "$@" ;;
    status)    _ferry_forwarder_status "$@" ;;
    detect)    _ferry_forwarder_detect "$@" ;;
    ""|-h|--help|help) _ferry_forwarder_usage ;;
    *) echo "ferry forwarder: unknown subcommand '$sub'" >&2; _ferry_forwarder_usage >&2; return 2 ;;
  esac
}

# 0 when something holds <host:port>: a connect that succeeds (catches a
# wildcard listener, any user's), or a bind that fails. Not lsof: without root
# it misses other users' sockets.
_ferry_forwarder_port_busy() {
  python3 - "${1%:*}" "${1##*:}" <<'PY' 2>/dev/null
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    socket.create_connection((host, port), timeout=1).close()
    sys.exit(0)
except OSError:
    pass
s = socket.socket()
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
try:
    s.bind((host, port))
except OSError:
    sys.exit(0)
finally:
    s.close()
sys.exit(1)
PY
}

_ferry_forwarder_render_plist() {
  python3 - "$FERRY_FORWARDER_LABEL" "$(_ferry_forwarder_script_path)" "$1" "$2" "$(_ferry_forwarder_log_path)" <<'PY'
import plistlib, sys
label, script, listen, target, log = sys.argv[1:6]
d = {
    "Label": label,
    "ProgramArguments": ["/usr/bin/perl", script, listen, target],
    "RunAtLoad": True,
    "KeepAlive": True,
    "ThrottleInterval": 10,
    "StandardOutPath": log,
    "StandardErrorPath": log,
}
sys.stdout.buffer.write(plistlib.dumps(d))
PY
}

_ferry_forwarder_install() {
  local listen="" target="" dry_run=0 quiet=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --listen)  [[ $# -ge 2 ]] || { echo "ferry forwarder install: --listen needs 127.0.0.1:PORT" >&2; return 2; }
                 listen="$2"; shift 2 ;;
      --target)  [[ $# -ge 2 ]] || { echo "ferry forwarder install: --target needs HOST:PORT" >&2; return 2; }
                 target="$2"; shift 2 ;;
      --dry-run) dry_run=1; shift ;;
      --quiet)   quiet=1; shift ;;
      *) echo "ferry forwarder install: unknown option '$1'" >&2; return 2 ;;
    esac
  done
  if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "ferry forwarder: macOS only (Local Network privacy and launchd are macOS features)." >&2
    return 1
  fi
  if (( ! CLIENT_MODE )); then
    echo "ferry forwarder: this machine is not a client (no ~/.config/ferry/client.json); the forwarder relays a client to its host." >&2
    return 1
  fi
  if [[ -z "$target" ]]; then
    if [[ -z "$CLIENT_HOST" ]]; then
      echo "ferry forwarder: client.json has no 'host'; pass --target HOST:PORT" >&2
      return 1
    fi
    target="$CLIENT_HOST:${CLIENT_PORT:-8090}"
  fi
  [[ -n "$listen" ]] || listen="${FERRY_FORWARDER_LISTEN:-127.0.0.1:${target##*:}}"
  if [[ ! "$target" =~ '^[A-Za-z0-9.-]+:[0-9]+$' ]]; then
    echo "ferry forwarder: bad --target '$target' (want HOST:PORT)" >&2
    return 2
  fi
  if [[ ! "$listen" =~ '^(127\.[0-9]+\.[0-9]+\.[0-9]+|localhost):[0-9]+$' ]]; then
    echo "ferry forwarder: --listen must be a loopback address (127.0.0.1:PORT); '$listen' would open the relay to the network" >&2
    return 2
  fi
  [[ "$listen" == localhost:* ]] && listen="127.0.0.1:${listen#localhost:}"
  local lport="${listen##*:}" o
  if [[ "$listen" == 127.* ]]; then
    for o in ${(s:.:)${listen%:*}}; do
      (( o <= 255 )) || { echo "ferry forwarder: bad --listen '$listen'" >&2; return 2; }
    done
  fi
  for o in "$lport" "${target##*:}"; do
    (( o >= 1 && o <= 65535 )) || { echo "ferry forwarder: port $o is out of range" >&2; return 2; }
  done
  # A loopback target on the listen port would make the relay dial itself and
  # fork without end. A loopback target is pointless anyway (loopback is never
  # blocked), but a different port is allowed (an ssh tunnel, a test).
  local thost="${${target%:*}:l}"
  if [[ ( "$thost" == 127.* || "$thost" == localhost || "$thost" == 0.0.0.0 || "$thost" == 0 ) && "${target##*:}" == "$lport" ]]; then
    echo "ferry forwarder: the target $target is the listen address itself; the relay would dial itself. Pick another port with --listen 127.0.0.1:PORT" >&2
    return 2
  fi
  local lc="${FERRY_LAUNCHCTL:-launchctl}" dom="gui/$(id -u)" plist script log xml rc=0
  plist="$(_ferry_forwarder_plist_path)"
  script="$(_ferry_forwarder_script_path)"
  log="$(_ferry_forwarder_log_path)"
  xml="$(_ferry_forwarder_render_plist "$listen" "$target")" || rc=$?
  if (( rc != 0 )) || [[ -z "$xml" ]]; then
    echo "ferry forwarder: could not generate the plist (python3 missing?)" >&2
    return 1
  fi

  if (( dry_run )); then
    echo "# would write $script (the relay, run by /usr/bin/perl)"
    echo "# would write $plist:"
    print -r -- "$xml"
    echo "# would run: $lc bootout $dom/$FERRY_FORWARDER_LABEL"
    echo "# would run: $lc bootstrap $dom $plist"
    echo "# would check: curl http://$listen/v1/models"
    return 0
  fi

  # A port held by someone else is refused BEFORE our running copy is stopped,
  # so a refused install never leaves the tools wired to a dead relay. Only
  # when the port is ours (our plist listens there) do we stop it and reuse it.
  local old; old="$(_ferry_forwarder_read_plist)"
  if _ferry_forwarder_port_busy "$listen" && [[ "${old%% *}" != "$listen" ]]; then
    echo "ferry forwarder: something already listens on port $lport; refusing (pick another with --listen 127.0.0.1:PORT):" >&2
    lsof -nP -iTCP:"$lport" -sTCP:LISTEN >&2 2>/dev/null || true
    return 1
  fi
  if "$lc" bootout "$dom/$FERRY_FORWARDER_LABEL" >/dev/null 2>&1; then
    local w=0
    while _ferry_forwarder_port_busy "$listen" && (( w < 10 )); do sleep 0.5; w=$(( w + 1 )); done
  fi
  if _ferry_forwarder_port_busy "$listen"; then
    echo "ferry forwarder: something already listens on port $lport; refusing (pick another with --listen 127.0.0.1:PORT):" >&2
    lsof -nP -iTCP:"$lport" -sTCP:LISTEN >&2 2>/dev/null || true
    return 1
  fi

  mkdir -p "${script:h}" "${plist:h}" "${log:h}" || return 1
  local tmp="${script}.tmp.$$"
  _ferry_forwarder_perl > "$tmp" || { rm -f "$tmp"; return 1; }
  chmod 0755 "$tmp"
  if ! /usr/bin/perl -c "$tmp" >/dev/null 2>&1; then
    rm -f "$tmp"
    echo "ferry forwarder: the relay script does not compile under /usr/bin/perl" >&2
    return 1
  fi
  mv -f "$tmp" "$script" || { rm -f "$tmp"; return 1; }
  tmp="${plist}.tmp.$$"
  print -r -- "$xml" > "$tmp" || { rm -f "$tmp"; return 1; }
  mv -f "$tmp" "$plist" || { rm -f "$tmp"; return 1; }

  local attempt=1
  while (( attempt <= 3 )); do
    rc=0
    "$lc" bootstrap "$dom" "$plist" >/dev/null 2>&1 || rc=$?
    (( rc == 0 )) && break
    (( attempt < 3 )) && sleep 1
    attempt=$(( attempt + 1 ))
  done
  if (( rc != 0 )); then
    echo "ferry forwarder: wrote $plist but 'launchctl bootstrap' failed (rc=$rc); it loads at next login." >&2
    return 1
  fi
  (( quiet )) || echo "ferry forwarder: installed $FERRY_FORWARDER_LABEL: $listen -> $target"

  local i=0 ok=0
  while (( i < 10 )); do
    if _ferry_forwarder_answers "$listen" 3; then ok=1; break; fi
    sleep 0.5
    i=$(( i + 1 ))
  done
  if (( ! ok )); then
    echo "ferry forwarder: the relay is installed, but http://$listen/v1/models did not answer; see $log" >&2
    echo "  (is the host up? ferry forwarder detect)" >&2
    return 1
  fi
  if (( ! quiet )); then
    echo "  the host answered through http://$listen"
    echo "  plist $plist"
    echo "  log   $log"
    echo "  Re-wire your tools so they use it: ferry update   (or re-run ferry opencode / ferry claude)"
  fi
  return 0
}

_ferry_forwarder_uninstall() {
  [[ $# -eq 0 ]] || { echo "ferry forwarder uninstall: unexpected argument '$1'" >&2; return 2; }
  local lc="${FERRY_LAUNCHCTL:-launchctl}" dom="gui/$(id -u)" plist script pair had=0
  plist="$(_ferry_forwarder_plist_path)"
  script="$(_ferry_forwarder_script_path)"
  pair="$(_ferry_forwarder_read_plist)"
  if "$lc" bootout "$dom/$FERRY_FORWARDER_LABEL" >/dev/null 2>&1; then
    echo "ferry forwarder: stopped $dom/$FERRY_FORWARDER_LABEL"; had=1
  fi
  local f
  for f in "$plist" "$script"; do
    if [[ -e "$f" ]]; then rm -f -- "$f" || return 1; echo "ferry forwarder: removed $f"; had=1; fi
  done
  if (( ! had )); then
    echo "ferry forwarder: not installed"
    return 0
  fi
  echo "ferry forwarder: uninstalled (the log $(_ferry_forwarder_log_path) is kept)"
  if [[ -n "$pair" ]]; then
    echo "  Tools wired through http://${pair%% *} now point at a closed port. Point them back at the host: ferry update"
  else
    echo "  If tools were wired through the relay, point them back at the host: ferry update"
  fi
  return 0
}

_ferry_forwarder_status() {
  [[ $# -eq 0 ]] || { echo "ferry forwarder status: unexpected argument '$1'" >&2; return 2; }
  local lc="${FERRY_LAUNCHCTL:-launchctl}" plist log pair
  plist="$(_ferry_forwarder_plist_path)"
  log="$(_ferry_forwarder_log_path)"
  pair="$(_ferry_forwarder_read_plist)"
  if [[ -f "$plist" ]]; then echo "installed: yes ($plist)"; else echo "installed: no"; fi
  if "$lc" print "gui/$(id -u)/$FERRY_FORWARDER_LABEL" >/dev/null 2>&1; then
    echo "loaded:    yes"
  else
    echo "loaded:    no"
  fi
  if [[ -n "$pair" ]]; then
    echo "relay:     ${pair%% *} -> ${pair#* }"
    if _ferry_forwarder_answers "${pair%% *}" 3; then
      echo "answering: yes"
    else
      echo "answering: no (see $log)"
    fi
  fi
  if [[ -f "$log" ]]; then
    echo "last lines of $log:"
    tail -n 5 "$log" | sed 's/^/  /'
  fi
  return 0
}

_ferry_forwarder_detect() {
  [[ $# -eq 0 ]] || { echo "ferry forwarder detect: unexpected argument '$1'" >&2; return 2; }
  if (( ! CLIENT_MODE )) || [[ -z "$CLIENT_HOST" ]]; then
    echo "ferry forwarder detect: no client profile (~/.config/ferry/client.json with a host); nothing to test against." >&2
    return 1
  fi
  local rc=0
  _ferry_localnet_diagnose "$CLIENT_HOST" "${CLIENT_PORT:-8090}" || rc=$?
  print -r -- "$_FERRY_LN_MSG"
  return $rc
}

# `ferry status` (client): the forwarder line, the Local Network diagnosis,
# and a warning when opencode is wired to a loopback relay that is not answering.
_ferry_forwarder_status_lines() {
  _ferry_colors
  local pair listen target
  pair="$(_ferry_forwarder_read_plist)"
  if [[ -z "$pair" ]]; then
    echo "forwarder:           not installed"
  else
    listen="${pair%% *}"; target="${pair#* }"
    if _ferry_forwarder_answers "$listen" 2; then
      echo "forwarder:           ${C_GREEN}up${C_RESET} ($listen -> $target)"
    else
      echo "forwarder:           ${C_RED}installed, not answering${C_RESET} ($listen -> $target; ferry forwarder status)"
    fi
  fi

  local oc="${OPENCODE_CONFIG:-$HOME/.config/opencode/opencode.json}" base=""
  if [[ -f "$oc" ]]; then
    base="$(python3 - "$oc" <<'PY' 2>/dev/null || true
import json, re, sys
try:
    t = open(sys.argv[1]).read()
    try:
        d = json.loads(t)
    except Exception:
        d = json.loads(re.sub(r'(?m)^\s*//.*$', '', t))
    print(d["provider"]["ferry"]["options"]["baseURL"])
except Exception:
    pass
PY
)"
  fi
  if [[ "$base" =~ '^http://(127\.[0-9.]+|localhost):([0-9]+)' ]]; then
    local hp="${match[1]}:${match[2]}"
    if [[ "$hp" != "$CLIENT_HOST:$CLIENT_PORT" ]] && ! _ferry_forwarder_answers "$hp" 2; then
      echo "${C_YELLOW}opencode is wired to http://$hp, which is not answering.${C_RESET}"
      echo "  Start the forwarder (ferry forwarder install) or point opencode back at the host (ferry update)."
    fi
  fi
}

_ferry_forwarder_status_diagnosis() {
  _ferry_colors
  local rc=0 fwd
  _ferry_localnet_diagnose "$CLIENT_HOST" "$CLIENT_PORT" || rc=$?
  if (( rc == 3 )); then
    fwd="$(_ferry_forwarder_for "$CLIENT_HOST" "$CLIENT_PORT")"
    if [[ -n "$fwd" ]]; then
      echo "${C_YELLOW}Local Network privacy blocks non-Apple apps from http://$CLIENT_HOST:$CLIENT_PORT; the forwarder (http://$fwd) relays around it.${C_RESET}"
      echo "  A tool that still fails is wired to the host directly: ferry update"
    else
      print -r -- "${C_RED}${_FERRY_LN_MSG}${C_RESET}"
    fi
  elif (( rc == 0 )) && [[ -n "$(_ferry_forwarder_for "$CLIENT_HOST" "$CLIENT_PORT")" ]]; then
    print -r -- "${_FERRY_LN_MSG%%$'\n'*}"
  else
    print -r -- "$_FERRY_LN_MSG"
  fi
}

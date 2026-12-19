
# Reverse expose — the symmetric half of ferry.
#
# Everything else in ferry pushes HOST -> CLIENT: inference, files, the forward
# proxy. This is the other direction, and it exists because of a topology ferry
# already assumes: a trusted host, and clients that can only reach it OUTBOUND.
# A locked-down laptop (a managed firewall that resets inbound connections, a
# corporate proxy that kills every tunnel service) can still publish its own local
# service — an opencode server, a dev server, a notebook — to a phone or another
# machine on the LAN, by dialling the host and letting the host do the listening.
#
#   host:    ferry relay                      # accept registrations, publish ports
#   client:  ferry expose 4290 --as 4290      # "serve my 127.0.0.1:4290 from the host"
#
# HOW THE BYTES MOVE. Two kinds of connection, BOTH dialled by the client, so
# nothing ever connects INTO the client:
#
#   control  client -> relay, held open. Carries {"op":"register"}, then one
#            {"op":"open","id":N} from the relay per inbound public connection.
#   data     client -> relay, one per public connection. The client dials its own
#            127.0.0.1:<local-port> and pumps bytes between the two sockets.
#
# The relay parks each accepted public socket until its matching data connection
# arrives, then splices them. When the control connection drops, the public
# listener and everything parked behind it are closed — an exposure cannot outlive
# the client that asked for it.
#
# WHAT THIS IS NOT: an auth layer for the service being exposed. The token proves
# that whoever REGISTERED is your client; it says nothing about whoever connects
# to the published port. Expose something that has its own authentication.
cmd_relay() {
  if (( CLIENT_MODE )); then
    echo "Error: Command 'ferry relay' is only available on the LLM-Ferry Host Mac."
    echo "       The client side is 'ferry expose <port>'."
    exit 1
  fi

  local relay_port="$RELAY_PORT" bind_addr="" bind_given=0 foreground=0 show_token=0
  # Default, not empty: a hand-run `ferry relay --foreground` should be just as
  # killable by `ferry down` as a backgrounded one.
  local marker="ferry-relay-marker"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --port)       relay_port="$2"; shift 2 ;;
      --bind)       if [[ $# -lt 2 ]]; then echo "Error: --bind needs an address list"; exit 1; fi
                    bind_addr="$2"; bind_given=1; shift 2 ;;
      --foreground) foreground=1; shift ;;
      --token)      show_token=1; shift ;;
      # Internal: the background launch hands its RESOLVED list to the foreground
      # child, which must not overwrite the remembered (symbolic) choice.
      --resolved-bind) bind_addr="$2"; bind_given=2; shift 2 ;;
      # Sentinel carried into the SERVER's argv so `ferry down` can find it; the
      # same trick cmd_share uses. It must ride on the process that actually holds
      # the port, which is why the python is exec'd below rather than spawned.
      --marker)     marker="$2"; shift 2 ;;
      -h|--help)
        echo "Usage: ferry relay [--port P] [--bind ADDR] [--foreground] [--token]"
        echo "  --port P      control port clients dial [default: $RELAY_PORT]"
        echo "  --bind LIST   what published ports bind to, comma-separated [default: 0.0.0.0, every interface]"
        echo "                  each entry: an IPv4, lan (this host's LAN address) or zerotier (its ZeroTier one),"
        echo "                  resolved at each start: --bind lan,zerotier serves the LAN and a ZeroTier phone only"
        echo "                  --bind 127.0.0.1 keeps an exposure on this machine only"
        echo "                  remembered in ~/.config/ferry/relay-bind (so 'ferry boot' reuses it);"
        echo "                  --bind default forgets it"
        echo "  --foreground  run in this terminal instead of the background"
        echo "  --token       print the shared token and exit"
        echo "Stop it with 'ferry down'."
        return 0 ;;
      *) echo "Unknown option for 'ferry relay': $1"; exit 1 ;;
    esac
  done

  # The token is what separates "a client of yours" from "anything on the LAN".
  # Generated once, 0600, and never written to a log — only to this terminal,
  # because the human is the transport that carries it to the client.
  mkdir -p "$HOME/.config/ferry"
  if [[ ! -f "$RELAY_TOKEN_FILE" ]]; then
    python3 -c "import secrets; print(secrets.token_urlsafe(24))" > "$RELAY_TOKEN_FILE"
    chmod 600 "$RELAY_TOKEN_FILE"
  fi
  local token; token="$(cat "$RELAY_TOKEN_FILE")"

  if (( show_token )); then
    echo "$token"
    return 0
  fi

  # Which addresses published ports bind to. An explicit --bind is remembered, so
  # 'ferry boot' (which runs a bare 'ferry relay') brings the same choice back.
  if (( bind_given == 1 )); then
    if [[ "$bind_addr" == "default" ]]; then
      rm -f "$RELAY_BIND_FILE"
      bind_addr=""
    else
      local _berr _brc=0
      _berr="$(_relay_bind_resolve "$bind_addr" 2>&1 >/dev/null)" || _brc=$?
      if (( _brc == 2 )); then
        echo "Error: --bind: $_berr"
        exit 1
      fi
      print -r -- "$bind_addr" > "$RELAY_BIND_FILE"
    fi
  elif (( bind_given == 0 )) && [[ -f "$RELAY_BIND_FILE" ]]; then
    bind_addr="$(head -n 1 "$RELAY_BIND_FILE" | tr -d '[:space:]')"
  fi
  [[ -n "$bind_addr" ]] || bind_addr="0.0.0.0"
  local bind_spec="$bind_addr"
  if (( bind_given != 2 )); then
    local _brc=0
    bind_addr="$(_relay_bind_resolve "$bind_spec")" || _brc=$?
    if (( _brc == 2 )) || [[ -z "$bind_addr" ]]; then
      echo "Error: none of the bind addresses '$bind_spec' resolve on this host:"
      _relay_bind_resolve "$bind_spec" 2>&1 >/dev/null | sed 's/^/       /'
      exit 1
    fi
    if (( _brc == 1 )); then
      _relay_bind_resolve "$bind_spec" 2>&1 >/dev/null | sed 's/^/WARNING: skipping /'
    fi
  fi

  # The host's tmux key: the one identity `ferry tmux` offers, and the only key a
  # client's no-sudo sshd (`ferry expose-tmux --user-sshd`) will accept. Made once
  # here, before either launch path, so the background child finds it in place.
  if [[ ! -f "$TMUX_KEY_FILE" ]]; then
    ssh-keygen -q -t ed25519 -N '' -C "ferry-tmux@$(hostname -s 2>/dev/null || echo host)" -f "$TMUX_KEY_FILE" >/dev/null \
      && chmod 600 "$TMUX_KEY_FILE"
  fi

  # Ports ferry itself owns are refused as publish targets, so an exposure can
  # never quietly shadow the inference endpoint or the share server. Built from
  # the same constants those services use — 8091 is the dashboard, which is a
  # literal there too; 8093 and 8100 are the retired local-sub and
  # local-schematron ports, kept reserved so a pre-v1.55.0 server still
  # holding one is never shadowed.
  local reserved="$PORT,8091,$SHARE_PORT,$HF_PORT,$PROXY_PORT,$LOCAL_ORCH_PORT,8093,8100,$SCHEMATRON_PORT,$relay_port,$VNC_PORT"
  # The extra local models' supervisor and backend ports (LOCAL_EXTRA_MODELS).
  local _xp
  for _xp in $(_ferry_local_extra_ports); do
    reserved+=",$_xp"
  done

  if (( ! foreground )); then
    local _holder _rc
    _rc=0; _holder=$(_ferry_port_holder "$relay_port" ferry-relay-marker) || _rc=$?
    if (( _rc == 0 )); then
      echo "Error: port $relay_port is already in use — a relay is already running."
      echo "       'ferry down' stops it, or pass --port to use another."
      exit 1
    elif (( _rc == 2 )); then
      echo "Error: port $relay_port is held by another process, not ferry's: $_holder"
      echo "       Free it, or pass --port to use another."
      exit 1
    fi

    # The expose line below carries the relay TOKEN — a value meant to be copied,
    # so it must reach a pipe or a log as plain text (see _ferry_colors).
    _ferry_colors
    echo "================================================================="
    echo "                    LLM-FERRY REVERSE RELAY"
    echo "================================================================="
    echo "Control port:   $relay_port   (clients dial this, outbound)"
    local _bind_note=""
    [[ "$bind_spec" != "$bind_addr" ]] && _bind_note="  (from: $bind_spec)"
    echo "Published ports bind to: ${bind_addr//,/, }$_bind_note"
    echo "Log:            $RELAY_LOG"
    echo "================================================================="
    echo ">>> On the client, publish a local service through this host:"
    echo "    ${C_GREEN}ferry expose <local-port> --as <public-port> --token -${C_RESET}"
    echo "    (paste the token at the hidden prompt; 'ferry relay --token' prints it here."
    echo "     The client saves it after the first successful run.)"
    echo ""
    echo ">>> Whatever you expose keeps its OWN auth. The relay authenticates the"
    echo "    client that registers, never the visitors who reach the port."
    echo "================================================================="

    _ferry_reset_log "$RELAY_LOG"
    # Re-invoke this same script in --foreground rather than duplicating the
    # server: one implementation, one heredoc, and the sentinel lands in argv.
    nohup "$FERRY_BIN_PATH" relay --foreground --port "$relay_port" --resolved-bind "$bind_addr" \
      --marker ferry-relay-marker > "$RELAY_LOG" 2>&1 & disown
    sleep 1
    if lsof -nP -iTCP:"$relay_port" -sTCP:LISTEN >/dev/null 2>&1; then
      echo ">>> Relay running in the background. 'ferry status' lists published ports;"
      echo "    'ferry down' stops it."
    else
      echo "    WARNING: the relay is not listening. See $RELAY_LOG"
      exit 1
    fi
    return 0
  fi

  # exec, and the sentinel as the last argv: the process that ends up holding the
  # port must be the one `ferry down` can match. Spawning the python as a child of
  # this shell put the sentinel on the PARENT — `pkill -f ferry-relay-marker` then
  # killed the wrapper, reported success, and left the relay listening. The python
  # reads argv[1:7] and ignores the rest, exactly as the share server does — so the
  # marker stays the LAST argv and anything new goes BEFORE it.
  exec python3 - "$relay_port" "$bind_addr" "$RELAY_TOKEN_FILE" "$RELAY_STATE_FILE" "$reserved" "${TMUX_KEY_FILE}.pub" "$marker" <<'PYEOF'
import hmac, json, os, re, socket, sys, threading, time

port, bind_addr, token_file, state_file, reserved_csv, tmux_pub_file = sys.argv[1:7]
port = int(port)
reserved = {int(p) for p in reserved_csv.split(",") if p.strip()}
# One or more IPv4s, comma-separated (`ferry relay --bind lan,zerotier`, resolved by
# the shell). Each published port gets one listener per address.
bind_addrs = [a.strip() for a in bind_addr.split(",") if a.strip()] or ["0.0.0.0"]

def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)

def token():
    with open(token_file) as f:
        return f.read().strip()

def read_line(sock, limit=4096):
    """Read one \\n-terminated line ONE BYTE AT A TIME.

    Deliberately not sock.makefile(): a buffered reader can swallow the first
    bytes of the stream that follows the handshake into its readahead, and on a
    data connection whose service greets first (SSH, SMTP, anything chatty) those
    bytes are then lost with no error anywhere.
    """
    buf = bytearray()
    while len(buf) < limit:
        b = sock.recv(1)
        if not b:
            return None
        if b == b"\n":
            return bytes(buf)
        buf += b
    return None

def send_json(sock, obj):
    sock.sendall((json.dumps(obj) + "\n").encode())

# --- shared state -----------------------------------------------------------
pending = {}                       # conn id -> public socket awaiting its data conn
pending_lock = threading.Lock()
next_cid = [0]                     # guarded by pending_lock
published = {}                     # public port -> what `ferry status` reports
published_lock = threading.Lock()

def write_state():
    with published_lock:
        snapshot = {str(k): v for k, v in published.items()}
    tmp = state_file + ".tmp"
    with open(tmp, "w") as f:
        json.dump(snapshot, f, indent=2)
    os.replace(tmp, state_file)     # atomic: `ferry status` never reads a half-file

def close_quietly(sock):
    try:
        sock.close()
    except OSError:
        pass

def keepalive(sock):
    """TCP keepalive: probe after 60 s idle, every 15 s, give up after 4 misses."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for opt, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPALIVE", 60),
                       ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
        if hasattr(socket, opt):
            try:
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), value)
            except OSError:
                pass

def pump(src, dst):
    try:
        while True:
            chunk = src.recv(65536)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass

def splice(a, b):
    """Pump both directions, and do not return until both are done."""
    t = threading.Thread(target=pump, args=(a, b), daemon=True)
    t.start()
    pump(b, a)
    t.join(timeout=5)
    close_quietly(a)
    close_quietly(b)

# --- one registered client --------------------------------------------------
def serve_registration(ctrl, addr, req):
    public_port = int(req.get("public_port", 0))
    label = str(req.get("label", ""))[:120]
    kind = req.get("kind") if req.get("kind") in ("vnc", "tmux") else "tcp"
    # The client's login name, kept only if it is safe to hand to `ssh user@host`
    # later; anything else (or nothing, from an older client) is dropped.
    user = req.get("user")
    user = user if isinstance(user, str) and re.fullmatch(r"[A-Za-z0-9._-]{1,64}", user) else None
    if public_port < 1024 or public_port > 65535:
        send_json(ctrl, {"ok": False, "error": f"public port {public_port} out of range (1024-65535)"})
        return
    if public_port in reserved:
        send_json(ctrl, {"ok": False,
                         "error": f"port {public_port} belongs to ferry itself; pick another"})
        return

    # One listener per bind address. An address that cannot be bound right now (a
    # ZeroTier interface that went away since the relay started) is skipped and
    # logged; the registration fails only when NONE binds.
    listeners, bound, errors = [], [], []
    for a in bind_addrs:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((a, public_port))
            listener.listen(64)
        except OSError as e:
            errors.append(f"cannot bind {a}:{public_port} ({e})")
            close_quietly(listener)
            continue
        listeners.append(listener)
        bound.append(a)
    if not listeners:
        send_json(ctrl, {"ok": False, "error": "; ".join(errors)})
        return
    for err in errors:
        log(f"{err}; serving port {public_port} on {', '.join(bound)} only")
    bind_str = bound[0]

    # "bind" stays one address (what older readers parse); "binds" lists them all.
    send_json(ctrl, {"ok": True, "public_port": public_port, "bind": bind_str, "binds": bound})
    with published_lock:
        published[public_port] = {"client": addr[0], "label": label, "kind": kind,
                                  "since": time.strftime("%Y-%m-%d %H:%M:%S"), "bind": bind_str,
                                  "binds": bound}
        if user:
            published[public_port]["user"] = user
        # Set only by a client running its own no-sudo sshd: that sshd has a
        # different host key than the system one, which `ferry tmux` must know.
        if req.get("sshd") == "user":
            published[public_port]["sshd"] = "user"
    write_state()
    log(f"published {','.join(bound)}:{public_port} for {addr[0]} {('(' + label + ')') if label else ''}")

    ctrl_lock = threading.Lock()
    stop = threading.Event()

    def accept_loop(listener):
        while not stop.is_set():
            try:
                pub, who = listener.accept()
            except OSError:
                break
            # Ids come from ONE relay-wide counter: `pending` is shared by every
            # registration and every listener, so a per-registration count would
            # let two of them park different sockets under the same id.
            with pending_lock:
                next_cid[0] += 1
                cid = next_cid[0]
                pending[cid] = pub
            try:
                with ctrl_lock:
                    send_json(ctrl, {"op": "open", "id": cid})
            except OSError:
                with pending_lock:
                    pending.pop(cid, None)
                close_quietly(pub)
                break
            # A client that never dials back must not leak the parked socket.
            threading.Timer(30.0, reap, args=(cid,)).start()

    def reap(cid):
        with pending_lock:
            sock = pending.pop(cid, None)
        if sock is not None:
            log(f"conn {cid} was never claimed by the client — dropping it")
            close_quietly(sock)

    for listener in listeners:
        threading.Thread(target=accept_loop, args=(listener,), daemon=True).start()

    # The control connection carries nothing else from the client, so a read that
    # returns empty IS the disconnect. That is the teardown signal.
    try:
        while True:
            if not ctrl.recv(1):
                break
    except OSError:
        pass
    finally:
        stop.set()
        for listener in listeners:
            close_quietly(listener)
        with published_lock:
            published.pop(public_port, None)
        write_state()
        with pending_lock:
            orphans = list(pending.values())
            pending.clear()
        for sock in orphans:
            close_quietly(sock)
        log(f"unpublished {','.join(bound)}:{public_port} (client {addr[0]} disconnected)")

def handle(sock, addr):
    sock.settimeout(20)
    line = read_line(sock)
    if line is None:
        close_quietly(sock)
        return
    try:
        req = json.loads(line.decode())
    except ValueError:
        close_quietly(sock)
        return
    if not hmac.compare_digest(str(req.get("token", "")), token()):
        log(f"rejected {req.get('op')} from {addr[0]}: bad token")
        try:
            send_json(sock, {"ok": False, "error": "bad token"})
        except OSError:
            pass
        close_quietly(sock)
        return

    op = req.get("op")
    if op == "register":
        sock.settimeout(None)
        # Keepalive on the control connection, because teardown is driven by
        # noticing that it closed. A client that vanishes WITHOUT closing — a lid
        # shut, Wi-Fi dropped, a laptop carried out of the building — leaves a
        # bare TCP socket that never reports anything, and the host would keep a
        # port published for an absent machine indefinitely.
        keepalive(sock)
        serve_registration(sock, addr, req)
        close_quietly(sock)
    elif op == "hostkey":
        # The PUBLIC half of the host's ferry tmux key, for a client's user sshd to
        # trust. Token-gated like everything else, though a public key is no secret.
        try:
            with open(tmux_pub_file) as f:
                pub = f.read().strip()
            if not pub or "\n" in pub:
                raise ValueError("not a one-line public key")
            send_json(sock, {"ok": True, "pubkey": pub})
        except (OSError, ValueError) as e:
            try:
                send_json(sock, {"ok": False, "error": f"host tmux key unavailable ({e})"})
            except OSError:
                pass
        close_quietly(sock)
    elif op == "data":
        cid = int(req.get("id", 0))
        with pending_lock:
            pub = pending.pop(cid, None)
        if pub is None:
            close_quietly(sock)
            return
        sock.settimeout(None)
        pub.settimeout(None)
        # The data channel crosses the network too. An idle ssh/tmux session
        # sends nothing on it, and a firewall or VPN agent on the path (Zscaler's
        # client connector, a NAT) drops a flow it has seen idle for a few
        # minutes: the session dies though both ends are still up.
        keepalive(sock)
        splice(pub, sock)
    else:
        close_quietly(sock)

server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("0.0.0.0", port))
server.listen(64)
write_state()
log(f"relay control listening on 0.0.0.0:{port}; published ports bind {bind_addr}")
try:
    while True:
        conn, addr = server.accept()
        threading.Thread(target=handle, args=(conn, addr), daemon=True).start()
except KeyboardInterrupt:
    pass
finally:
    with published_lock:
        published.clear()
    write_state()
PYEOF
}

# _relay_bind_resolve <list> — turn a comma-separated --bind list (IPv4s, lan,
# zerotier) into the IPv4 list the relay binds, deduplicated, on stdout. 0.0.0.0
# anywhere in it means every interface, so it alone is kept. rc 0 all resolved;
# rc 1 some did not (each reason on stderr, the rest still printed); rc 2 a word is
# not an address at all, or nothing resolved.
_relay_bind_resolve() {
  local spec="$1" item ip rc=0 any=0 bad=0
  local -a out=()
  for item in ${(s:,:)spec}; do
    item="${item//[[:space:]]/}"
    [[ -n "$item" ]] || continue
    case "$item" in
      lan|zerotier|zt) ;;
      *) if ! _ferry_is_ipv4 "$item"; then
           echo "'$item' is not an IPv4 address, lan or zerotier" >&2
           return 2
         fi ;;
    esac
    if ip="$(_ferry_resolve_addr "$item")"; then
      any=1
      (( ${out[(Ie)$ip]} )) || out+=("$ip")
    else
      echo "$item: $ip" >&2
      bad=1
    fi
  done
  (( any )) || { (( bad )) || echo "empty bind list" >&2; return 2; }
  if (( ${out[(Ie)0.0.0.0]} )); then
    out=(0.0.0.0)
  fi
  print -r -- "${(j:,:)out}"
  (( bad )) && return 1
  return 0
}

# _relay_token_resolve <flag-value> — print the relay token: the flag, then the
# environment, then whatever a previous run saved. Prints nothing if none is known.
# _relay_token_from_arg <flag> <value> — the token a --token/--token-file flag
# names, on stdout. `--token -` reads it with no echo from the terminal (or the
# first line of a pipe), so the key never sits on a command line or in shell
# history; `--token-file PATH` reads PATH's first line. rc 1 with the reason on
# stderr when nothing usable came back.
_relay_token_from_arg() {
  local flag="$1" val="$2" t=""
  if [[ "$flag" == "--token-file" ]]; then
    if [[ ! -r "$val" ]]; then
      print -u2 -- "Error: --token-file: cannot read '$val'"
      return 1
    fi
    IFS= read -r t < "$val" || [[ -n "$t" ]] || true
  elif [[ "$val" == "-" ]]; then
    if [[ -t 0 ]]; then
      print -u2 -n -- "Relay token (input hidden; on the host: ferry relay --token): "
      IFS= read -rs t || true
      print -u2 -- ""
    else
      IFS= read -r t || [[ -n "$t" ]] || true
    fi
  else
    print -u2 -- "Note: a token typed on the command line lands in shell history and 'ps'."
    print -u2 -- "      Prefer '--token -' (hidden prompt) or '--token-file PATH'."
    t="$val"
  fi
  t="${t//[[:space:]]/}"
  if [[ -z "$t" ]]; then
    print -u2 -- "Error: $flag gave an empty token"
    return 1
  fi
  print -r -- "$t"
}

_relay_token_resolve() {
  local t="$1"
  [[ -z "$t" ]] && t="${FERRY_RELAY_TOKEN:-}"
  if [[ -z "$t" && -f "$RELAY_TOKEN_FILE" ]]; then
    t="$(cat "$RELAY_TOKEN_FILE")"
  fi
  print -r -- "$t"
}

# cmd_expose — the client half. Foreground on purpose, like `ssh -N -R`: the
# exposure lasts exactly as long as you can see it running, so a laptop that
# closes its lid stops publishing instead of leaving a port open on the host.
cmd_expose() {
  local local_port="" public_port="" host="${CLIENT_HOST:-}" relay_port="$RELAY_PORT" token=""
  # expose-tmux sets expose_reconnect=1 (its default); a plain expose stays one-shot unless asked.
  local reconnect="${expose_reconnect:-0}"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --as)    public_port="$2"; shift 2 ;;
      --host)  host="$2"; shift 2 ;;
      --port)  relay_port="$2"; shift 2 ;;
      --reconnect)    reconnect=1; shift ;;
      --no-reconnect) reconnect=0; shift ;;
      --token|--token-file)
        if [[ $# -lt 2 ]]; then echo "Error: $1 needs a value ('--token -' prompts for it)"; exit 1; fi
        token="$(_relay_token_from_arg "$1" "$2")" || exit 1
        shift 2 ;;
      -h|--help)
        echo "Usage: ferry expose <local-port> [--as PUBLIC] [--host H] [--port P] [--reconnect] [--token - | --token-file PATH]"
        echo "  <local-port>  the port on THIS machine to publish (dialled as 127.0.0.1)"
        echo "  --as PUBLIC   the port it is served from on the host [default: same number]"
        echo "  --host H      the ferry host [default: the client profile's host]"
        echo "  --port P      the host's relay control port [default: $RELAY_PORT]"
        echo "  --token -     ask for the relay token ('ferry relay --token' on the host) with no"
        echo "                  echo, or read it from a pipe; saved to ~/.config/ferry/relay-token"
        echo "                  after a successful run, so later runs need no flag"
        echo "  --token-file PATH  read the token from PATH instead"
        echo "  --reconnect   when the tunnel drops (network change, host restart, sleep), dial again with"
        echo "                  backoff (2 s doubling to 60 s) instead of exiting; a bad token still exits."
        echo "                  Also retries an unreachable relay at start, so a login agent can run it"
        echo "  --no-reconnect  exit at the first drop (the default for 'ferry expose')"
        echo "  --token T     the token itself (discouraged: it lands in shell history and ps)"
        echo "  FERRY_RELAY_TOKEN in the environment is used when no flag is given"
        echo "Runs in the foreground — Ctrl-C stops publishing."
        return 0 ;;
      -*) echo "Unknown option for 'ferry expose': $1"; exit 1 ;;
      *)  if [[ -z "$local_port" ]]; then local_port="$1"; shift
          else echo "Unexpected argument: $1"; exit 1; fi ;;
    esac
  done

  if [[ -z "$local_port" ]]; then
    echo "Usage: ferry expose <local-port> [--as PUBLIC] [--host H] [--port P] [--token - | --token-file PATH]"
    exit 1
  fi
  public_port="${public_port:-$local_port}"

  if [[ -z "$host" ]]; then
    echo "Error: no host. Pass --host <mdns-or-ip>, or bootstrap this machine first"
    echo "       (a client profile at ~/.config/ferry/client.json supplies one)."
    exit 1
  fi

  # Token precedence: the flag, the environment, then whatever a previous run saved.
  token="$(_relay_token_resolve "$token")"
  if [[ -z "$token" ]]; then
    echo "Error: no relay token. Run 'ferry relay --token' on the host, then:"
    echo "       ferry expose $local_port --as $public_port --token -   (paste it at the hidden prompt)"
    exit 1
  fi

  echo ">>> Publishing 127.0.0.1:$local_port  ->  $host:$public_port"
  echo "    (through the relay control port $host:$relay_port — this machine only dials OUT)"
  echo "    Ctrl-C to stop."
  if [[ "${kind:-tcp}" == "vnc" ]]; then
    echo "    Native client: vnc://$host:$public_port"
    echo "    Browser:       http://$host:${VNC_PORT:-}/vnc/$public_port   (host runs 'ferry serve-vnc')"
  fi
  if [[ "${kind:-tcp}" == "tmux" ]]; then
    echo "    Host attaches with: ferry tmux $(hostname -s 2>/dev/null || echo client)"
  fi
  # exec, not a child: the tunnel's lifetime IS this process's lifetime. Run the
  # python as a child and `kill <the pid you started>` kills only the zsh wrapper,
  # leaving the control connection open and the host still publishing a port whose
  # client is gone. Interactive Ctrl-C signals the whole process group and papers
  # over that; anything supervising ferry by pid does not.
  # The token rides in the environment, not argv: argv is readable by every user
  # through ps, the environment only by this user.
  FERRY_EXPOSE_TOKEN="$token" exec python3 - "$host" "$relay_port" "$local_port" "$public_port" "-" "$RELAY_TOKEN_FILE" "$(hostname -s 2>/dev/null || echo client)" "${kind:-tcp}" "${expose_sshd:-}" "${expose_companion_pid:-}" "$reconnect" <<'PYEOF'
import atexit, json, os, signal, socket, sys, threading, time

host, relay_port, local_port, public_port, token, token_file, label, kind, sshd_mode, companion, reconnect = sys.argv[1:12]
reconnect = reconnect == "1"
token = os.environ.pop("FERRY_EXPOSE_TOKEN", "") or token
relay_port, local_port, public_port = int(relay_port), int(local_port), int(public_port)

# A companion process (the no-sudo sshd of `ferry expose-tmux`) lives exactly as
# long as this tunnel. atexit covers every way out of here (a normal return,
# sys.exit on a registration failure, Ctrl-C), and the SIGTERM handler turns
# `kill <pid>` into a SystemExit so it takes the same road.
def stop_companion():
    if not companion.isdigit():
        return
    pid = int(companion)
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    end = time.time() + 3
    while time.time() < end:
        try:
            done, _ = os.waitpid(pid, os.WNOHANG)   # reap it: a zombie still "exists"
        except ChildProcessError:
            return
        if done:
            return
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
        os.waitpid(pid, 0)
    except OSError:
        pass

atexit.register(stop_companion)
signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
signal.signal(signal.SIGHUP, lambda *_: sys.exit(129))

def read_line(sock, limit=4096):
    """One byte at a time — see the note in the relay half."""
    buf = bytearray()
    while len(buf) < limit:
        b = sock.recv(1)
        if not b:
            return None
        if b == b"\n":
            return bytes(buf)
        buf += b
    return None

def send_json(sock, obj):
    sock.sendall((json.dumps(obj) + "\n").encode())

def keepalive(sock):
    """Same settings as the relay half: probe after 60 s idle, every 15 s, 4 misses."""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    for opt, value in (("TCP_KEEPIDLE", 60), ("TCP_KEEPALIVE", 60),
                       ("TCP_KEEPINTVL", 15), ("TCP_KEEPCNT", 4)):
        if hasattr(socket, opt):
            try:
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), value)
            except OSError:
                pass

def pump(src, dst):
    try:
        while True:
            chunk = src.recv(65536)
            if not chunk:
                break
            dst.sendall(chunk)
    except OSError:
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass

def splice(a, b):
    t = threading.Thread(target=pump, args=(a, b), daemon=True)
    t.start()
    pump(b, a)
    t.join(timeout=5)
    for s in (a, b):
        try:
            s.close()
        except OSError:
            pass

def serve_one(cid):
    """One inbound public connection: dial our own service, dial the relay, splice."""
    try:
        local = socket.create_connection(("127.0.0.1", local_port), timeout=5)
    except OSError as e:
        print(f"    local service refused ({e}) — dropping connection {cid}", flush=True)
        # Still claim the parked socket so the relay stops holding it open.
        try:
            data = socket.create_connection((host, relay_port), timeout=10)
            send_json(data, {"op": "data", "token": token, "id": cid})
            data.close()
        except OSError:
            pass
        return
    try:
        data = socket.create_connection((host, relay_port), timeout=10)
        send_json(data, {"op": "data", "token": token, "id": cid})
    except OSError as e:
        print(f"    could not open a data channel ({e})", flush=True)
        local.close()
        return
    # create_connection's timeout STAYS on both sockets. Left there, the first
    # recv() that waits longer (5 s locally, 10 s on the tunnel) raises, pump()
    # ends and shuts the tunnel: an idle ssh/tmux session got "Connection closed
    # by remote host" while both ends were fine. The relay half already clears
    # its own. Then keep the flow alive through firewalls that drop idle ones.
    local.settimeout(None)
    data.settimeout(None)
    keepalive(data)
    splice(local, data)

class Refused(Exception):
    """The relay answered and said no. `permanent` means retrying cannot help."""
    def __init__(self, msg, permanent):
        super().__init__(msg)
        self.permanent = permanent

# A refusal no retry can fix: a wrong token, or a port the relay will never publish.
# Anything else ("cannot bind", which is what a still-live registration from before
# a network change looks like until the relay's keepalive notices it) is retried.
PERMANENT = ("bad token", "belongs to ferry", "out of range")

def register():
    """Dial the relay and register; returns the control socket. Raises OSError when
    the relay is unreachable or the connection dies mid-handshake, Refused when it says no.
    Returns (control socket, the relay's reply)."""
    ctrl = socket.create_connection((host, relay_port), timeout=10)
    try:
        send_json(ctrl, {"op": "register", "token": token, "public_port": public_port, "label": label,
                         "kind": kind, "user": os.environ.get("USER", ""),
                         **({"sshd": "user"} if sshd_mode == "user" else {})})
        reply = read_line(ctrl)
        if reply is None:
            raise Refused("the relay closed the connection during registration.", False)
        try:
            resp = json.loads(reply.decode())
        except ValueError:
            raise Refused("unreadable reply from the relay.", False)
        if not resp.get("ok"):
            err = str(resp.get("error", "unknown reason"))
            raise Refused(f"the relay refused the registration: {err}", any(p in err for p in PERMANENT))
    except BaseException:
        ctrl.close()
        raise
    return ctrl, resp

def save_token():
    """Only after a registration succeeded is the token known-good, so only then is it kept."""
    try:
        os.makedirs(os.path.dirname(token_file), exist_ok=True)
        try:
            with open(token_file) as f:
                saved = f.read().strip()
        except OSError:
            saved = None
        if saved != token:  # first run, or the host's token was rotated
            fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(token + "\n")
            os.chmod(token_file, 0o600)
    except OSError:
        pass

def stamp():
    return time.strftime("%Y-%m-%d %H:%M:%S")

def serve_control(ctrl):
    """Hand each {"op":"open"} to serve_one until the control connection ends.
    Returns normally on EOF; a dead peer surfaces as OSError from the keepalive."""
    ctrl.settimeout(None)
    keepalive(ctrl)
    while True:
        line = read_line(ctrl)
        if line is None:
            return
        try:
            msg = json.loads(line.decode())
        except ValueError:
            continue
        if msg.get("op") == "open":
            threading.Thread(target=serve_one, args=(int(msg["id"]),), daemon=True).start()

# Reconnect (`--reconnect`, the default for expose-tmux): a laptop that changes
# Wi-Fi network, sleeps, or loses the host for a while used to end this process at
# the first dropped control connection, and the published port stayed gone until
# somebody re-ran the command by hand. With reconnect on, every drop is followed by
# a fresh dial and registration, backing off 2 s, 4 s ... to RETRY_MAX; the user
# sshd companion lives on across retries. Only a permanent refusal (bad token, a
# port the relay will never publish) or a signal ends it.
RETRY_MAX = 60
attempt, first = 0, True
try:
    while True:
        try:
            ctrl, resp = register()
        except Refused as e:
            if first and not reconnect or e.permanent:
                print(f"Error: {e}")
                sys.exit(1)
            why = str(e)
        except OSError as e:
            if first and not reconnect:
                print(f"Error: cannot reach the relay at {host}:{relay_port} ({e})")
                print("       Is 'ferry relay' running on the host?")
                sys.exit(1)
            why = f"cannot reach the relay at {host}:{relay_port} ({e})"
        else:
            save_token()
            _binds = resp.get("binds") if isinstance(resp.get("binds"), list) else [resp.get("bind")]
            _where = ", ".join(f"{b}:{resp['public_port']}" for b in _binds)
            if first:
                print(f"    Published. Visitors reach it at {_where} on the host.", flush=True)
            else:
                print(f"[{stamp()}] Re-published at {_where} after {attempt} retr{'y' if attempt == 1 else 'ies'}.",
                      flush=True)
            first, attempt = False, 0
            try:
                serve_control(ctrl)
                why = "the relay closed the tunnel (host stopped, 'ferry down', or the network dropped)"
            except OSError as e:
                why = f"the control connection failed ({e})"
            finally:
                try:
                    ctrl.close()
                except OSError:
                    pass
            if not reconnect:
                print(f"\n>>> The relay closed the tunnel (host stopped, or 'ferry down').")
                sys.exit(1)
        first = False
        attempt += 1
        delay = min(RETRY_MAX, 2 ** min(attempt, 6))
        print(f"[{stamp()}] {why}; reconnecting in {delay} s (attempt {attempt}).", flush=True)
        time.sleep(delay)
except KeyboardInterrupt:
    print("\n>>> Stopped publishing.")
PYEOF
}

# rfb_preflight <port> — refuse to publish a port that is not speaking RFB.
# A VNC server greets FIRST ("RFB 003.008\n"), so one read settles it.
rfb_preflight() {
  python3 - "$1" <<'PYEOF'
import socket, sys
port = int(sys.argv[1])
# The connect and the greeting-read are two different failures: a refused/
# unreachable connect means nothing is listening at all, while a connect that
# succeeds but never sends "RFB " (including a read that times out or hits
# EOF) means something IS listening there, just not a VNC server.
try:
    s = socket.create_connection(("127.0.0.1", port), timeout=3)
except OSError as e:
    print(f"Error: nothing is listening on 127.0.0.1:{port} ({e}).")
    print("       Turn on Screen Sharing (macOS: System Settings > General > Sharing)")
    print("       or start your VNC server, then run this again.")
    sys.exit(1)
with s:
    s.settimeout(3)
    try:
        greeting = s.recv(12)
    except OSError:
        greeting = b""
    if not greeting.startswith(b"RFB "):
        print(f"Error: 127.0.0.1:{port} is not a VNC server (no RFB greeting; got {greeting[:12]!r}).")
        sys.exit(1)
    print(f"    VNC server on 127.0.0.1:{port} greets {greeting.strip().decode(errors='replace')}")
PYEOF
}

# cmd_expose_vnc — `ferry expose 5900` with a preflight and a kind tag, so the
# host can list it as a screen and serve the browser viewer for it.
cmd_expose_vnc() {
  local local_port="5900" passthrough=()
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --local) local_port="$2"; shift 2 ;;
      -h|--help)
        echo "Usage: ferry expose-vnc [--local PORT] [--as PUBLIC] [--host H] [--port P] [--token - | --token-file PATH]"
        echo "  --local PORT  the VNC server on THIS machine [default: 5900]"
        echo "  (every other flag is passed to 'ferry expose'; see 'ferry expose --help')"
        echo "Runs in the foreground — Ctrl-C stops publishing."
        return 0 ;;
      *) passthrough+=("$1"); shift ;;
    esac
  done
  if [[ -n "${local_port//[0-9]/}" || -z "$local_port" ]]; then
    echo "Error: --local must be a port number (got '$local_port')"
    exit 1
  fi
  rfb_preflight "$local_port" || exit 1
  local kind="vnc"
  cmd_expose "$local_port" "${passthrough[@]}"
}

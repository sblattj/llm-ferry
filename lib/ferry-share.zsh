
# _ferry_ensure_share_relay: bring the share server (:$SHARE_PORT) and the reverse
# relay (:$RELAY_PORT) up if they are not, and leave them alone if they are. They
# are plain background processes, so a host reboot drops both while `ferry up`
# restores only the endpoint; clients then cannot `ferry update` or `ferry
# expose-tmux`. Never restarts a listener that is already ferry's own (restarting
# the relay drops every published client). Returns 0 iff both ferry listeners are
# up on return, else 1. Never exits the shell. FERRY_SHARE_RELAY=0 skips it.
# The relay half runs only on hosts that chose a relay (RELAY_TOKEN_FILE exists,
# created the first time `ferry relay` runs): starting it opens a LAN listener.
_ferry_ensure_share_relay() {
  if [[ "${FERRY_SHARE_RELAY:-1}" == "0" ]]; then
    echo "    share server / relay ensure skipped (FERRY_SHARE_RELAY=0)"
    return 0
  fi
  local overall=0 spec name port marker sub holder rc waited
  for spec in "share server:${SHARE_PORT}:ferry-share-marker:share" "relay:${RELAY_PORT}:ferry-relay-marker:relay"; do
    name="${spec%%:*}"; spec="${spec#*:}"
    port="${spec%%:*}"; spec="${spec#*:}"
    marker="${spec%%:*}"; sub="${spec#*:}"
    if [[ "$sub" == "relay" && ! -f "$RELAY_TOKEN_FILE" ]]; then
      echo "    relay not set up on this host (run 'ferry relay' once to enable it); skipping"
      continue
    fi
    rc=0; holder=$(_ferry_port_holder "$port" "$marker") || rc=$?
    if (( rc == 0 )); then
      echo "    $name already on :$port"
      continue
    elif (( rc == 2 )); then
      echo "    WARNING: :$port is held by something that is not ferry's $name ($holder); not starting it."
      overall=1
      continue
    fi
    echo "    starting $name on :$port..."
    # Output discarded on purpose: the relay banner prints its token.
    "$FERRY_BIN_PATH" "$sub" >/dev/null 2>&1 || true
    waited=0
    while ! lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; do
      (( waited >= 10 )) && break
      sleep 1
      waited=$(( waited + 1 ))
    done
    rc=0; holder=$(_ferry_port_holder "$port" "$marker") || rc=$?
    if (( rc == 0 )); then
      echo "    $name is on :$port"
    else
      echo "    WARNING: $name did not come up on :$port (see $LOG_DIR)"
      overall=1
    fi
  done
  return $overall
}

cmd_share() {
  if (( CLIENT_MODE )); then
    echo "Error: Command 'ferry share' is only available on the LLM-Ferry Host Mac."
    exit 1
  fi

  local target_port="$SHARE_PORT"
  
  # Scan upwards to find an available port
  while lsof -nP -iTCP:"$target_port" -sTCP:LISTEN >/dev/null 2>&1; do
    echo ">>> Share port $target_port is already in use. Checking next port..."
    target_port=$((target_port + 1))
  done

  # The curl lines below are meant to be copied into another machine's shell,
  # so they must reach a pipe or a log as plain text (see _ferry_colors).
  _ferry_colors
  echo "================================================================="
  echo "                SHARING LLM-FERRY CLIENT BOOTSTRAPPER"
  echo "================================================================="
  echo "Serving directory: $APP_DIR"
  echo "Port bound:        $target_port"
  echo "================================================================="
  echo ">>> FIRST-TIME SETUP on any client laptop on the same LAN:"
  echo "    ${C_GREEN}curl -fsSL http://$MDNS_NAME:$target_port/client-bootstrap.sh | zsh${C_RESET}"
  echo "    (or: curl -fsSL http://$LAN_IP:$target_port/client-bootstrap.sh | zsh)"
  echo "    Narrow the integration scope on a laptop that already has its own setup:"
  echo "      ... /client-bootstrap.sh | zsh -s -- --profiles-only   (ferry's own profiles only)"
  echo "      ... /client-bootstrap.sh | zsh -s -- --no-opencode     (the CLI and nothing else)"
  echo "      ... /client-bootstrap.sh | zsh -s -- --no-claude       (skip the Claude Code wrappers)"
  echo "      ... /client-bootstrap.sh | zsh -s -- --no-cline        (skip the Cline (VS Code) wiring)"
  echo ""
  echo ">>> CATCH UP an already-bootstrapped client (re-pull the CLI, re-apply"
  echo "    the opencode takeover; leaves ~/.zshrc alone):"
  echo "    ${C_GREEN}curl -fsSL http://$MDNS_NAME:$target_port/client-reset.sh | zsh${C_RESET}"
  echo "    (or: curl -fsSL http://$LAN_IP:$target_port/client-reset.sh | zsh)"
  echo ""
  echo ">>> REMOVE ferry from a client (CLI, profile, wrappers, guardrails;"
  echo "    keeps opencode's own session history unless --full --yes):"
  echo "    ${C_GREEN}curl -fsSL http://$MDNS_NAME:$target_port/client-cleanup.sh | zsh -s -- --dry-run${C_RESET}"
  echo "    (drop --dry-run to apply)"
  echo "================================================================="
  echo ">>> Starting Dynamic Python HTTP share server in background..."

  # Launch the dynamic share server in background (log to share log)
  # The trailing "ferry-share-marker" arg is a stable kill sentinel for `ferry down` (see cmd_down);
  # the heredoc script only reads argv[1]/argv[2], so the extra arg is ignored at runtime.
  nohup python3 - "$target_port" "$APP_DIR" "ferry-share-marker" <<'PYEOF' > "$SHARE_LOG" 2>&1 & disown
import sys, os, socket, subprocess, json, tarfile, glob
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import socketserver

# HTTPServer.server_bind calls socket.getfqdn(host) before it listens. For
# 0.0.0.0 that is a reverse DNS lookup of this machine's own name, which stalls
# for over a minute where DNS never answers it (70 s on a CI runner), so the
# port stays closed and every caller waiting on it gives up. Nothing here reads
# server_name, so bind without the lookup.
class NoLookupHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


port = int(sys.argv[1])
directory = sys.argv[2]

# macOS advertises scutil's LocalHostName; other OSes (Linux/avahi) advertise the
# short hostname as <hostname>.local. Try scutil first, then fall back to the hostname.
mdns_name = subprocess.getoutput("scutil --get LocalHostName 2>/dev/null").strip().lower()
if mdns_name:
    mdns_name += ".local"
else:
    mdns_name = socket.gethostname().split(".")[0].lower() + ".local"

# Ferry transfer locations: the host's HuggingFace cache and the offered-files manifest.
HF_HUB = os.path.expanduser("~/.cache/huggingface/hub")
OFFERED = os.path.expanduser("~/.config/ferry/offered.json")
# Client telemetry (`ferry msg` / `ferry log`) lands here, NOT under the serving
# directory. `directory` is whatever tree the server was launched from, captured
# once at startup: a checkout that later moves or is deleted — a git worktree
# removed after the share server was started from it — turns every /hq POST into
# an unhandled exception and a bare 500. The client sees a failed send, the host
# sees nothing, and the message is gone. Observed 2026-08-26, two messages lost.
# Same stable-path treatment as OFFERED above, so telemetry outlives any checkout.
CLIENT_LOG = os.path.expanduser("~/.config/ferry/client_logs.txt")

class DynamicHandler(SimpleHTTPRequestHandler):
    def _tar_stream(self, root, arcname, deref=None):
        # Stream a tar of `root` back to the client.
        #
        # Dereferencing is per payload, not per server. deref=None (auto) resolves
        # symlinks into real content — the HuggingFace cache's snapshots/ links
        # point into ../../blobs, and a pulled model must be self-contained — EXCEPT
        # inside a *.app bundle: its code signature seals the symlink layout
        # (Versions/Current, sealed resources), and replacing a link with a copy
        # fails `codesign --verify` with "a sealed resource is missing or invalid".
        # deref=True/False (from offered.json) forces one behavior everywhere.
        # The root itself is always resolved, so a payload offered through a
        # symlink ships its target rather than a dangling link.
        self.send_response(200)
        self.send_header("Content-Type", "application/x-tar")
        self.end_headers()
        with tarfile.open(fileobj=self.wfile, mode="w|") as tar:
            self._tar_add(tar, root, arcname, deref, in_app=False, is_root=True)

    @classmethod
    def _tar_add(cls, tar, path, arc, deref, in_app, is_root=False):
        # TarFile.add reads tar.dereference when it builds each member's TarInfo,
        # so flipping it per entry and adding non-recursively gives per-subtree
        # behavior inside one stream.
        # The bundle boundary itself is followed (a symlink to an .app, e.g.
        # offer-links/ghostty -> Ghostty.app, ships the bundle, not a dangling
        # link, and is judged by its target's name); only what is INSIDE the
        # bundle keeps its symlinks.
        entering = not in_app and (path.rstrip("/").endswith(".app")
                                   or os.path.realpath(path).endswith(".app"))
        follow = is_root or (deref if deref is not None else (entering or not in_app))
        in_app = in_app or entering
        tar.dereference = follow
        tar.add(path, arcname=arc, recursive=False)
        if os.path.isdir(path) and (follow or not os.path.islink(path)):
            for child in sorted(os.listdir(path)):
                cls._tar_add(tar, os.path.join(path, child), arc + "/" + child,
                             deref, in_app)

    def do_GET(self):
        # Client-facing scripts get the host's live identity injected. Add a name
        # here and it is served the same way; serve it as a plain static file and
        # its placeholders reach the client verbatim, where they resolve to a
        # bogus `your-host.local` and the script fails at its first request.
        INJECTED = ("client-bootstrap.sh", "client-reset.sh")
        requested = self.path.rsplit("/", 1)[-1]
        if requested in INJECTED:
            file_path = os.path.join(self.directory, requested)
            if os.path.exists(file_path):
                try:
                    with open(file_path, "r", encoding="utf-8") as f:
                        content = f.read()
                    content = content.replace("HOST_MDNS_PLACEHOLDER", mdns_name)
                    content = content.replace("SHARE_PORT_PLACEHOLDER", str(port))
                    # v1.22.0: master_key deliberately does NOT ride this channel — the share server is unauthenticated, so injecting the key here would publish it to the whole LAN (clients bring it via FERRY_MASTER_KEY / --key, or it travels in client.json after they supply it).
                    # Also rewrite the script's own your-host.local fallback, so
                    # even the no-injection code path lands on the real host.
                    content = content.replace("your-host.local", mdns_name)
                    content = content.replace('"your-host.local"', f'"{mdns_name}"')
                    body = content.encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/x-sh")
                    # Content-Length MUST count BYTES, not characters: the script
                    # contains multi-byte UTF-8 (em-dashes), and a char-count header
                    # silently truncates the tail (an unterminated `echo "` at EOF,
                    # which the client's zsh reports as `unmatched "`).
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                except Exception as e:
                    print(f"Error performing dynamic replacement: {e}")

        # /pull/<model-id> — tar-stream a model from the host's local HuggingFace cache.
        if self.path.startswith("/pull/"):
            model_id = self.path[len("/pull/"):].strip("/")
            base = os.path.join(HF_HUB, "models--" + model_id.replace("/", "--"))
            snaps = sorted(glob.glob(os.path.join(base, "snapshots", "*")))
            if not snaps:
                self.send_response(404); self.end_headers()
                self.wfile.write(b"model not in host cache\n"); return
            self._tar_stream(snaps[-1], model_id.split("/")[-1]); return

        # /file/<name> — tar-stream a previously offered file/dir (see `ferry offer`).
        if self.path.startswith("/file/"):
            name = self.path[len("/file/"):].strip("/")
            offered = json.load(open(OFFERED)) if os.path.exists(OFFERED) else {}
            entry = offered.get(name)
            # An entry is a plain path, or {"path": ..., "deref": bool} when
            # `ferry offer --deref/--no-deref` pinned the tar behavior.
            if isinstance(entry, dict):
                p, deref = entry.get("path"), entry.get("deref")
            else:
                p, deref = entry, None
            if not isinstance(p, str) or not os.path.exists(p):
                self.send_response(404); self.end_headers()
                self.wfile.write(b"not offered\n"); return
            # The archive member keeps the path's own basename; the manifest key
            # (`ferry offer --as NAME`) is only the lookup name.
            self._tar_stream(p, os.path.basename(p.rstrip("/")), deref); return

        # /manifest — list the models in the host cache and the offered files.
        if self.path == "/manifest" or self.path.endswith("/manifest"):
            models = [os.path.basename(d)[len("models--"):].replace("--", "/")
                      for d in glob.glob(os.path.join(HF_HUB, "models--*"))]
            offered = json.load(open(OFFERED)) if os.path.exists(OFFERED) else {}
            body = json.dumps({"models": sorted(models), "files": sorted(offered.keys())}, indent=2).encode()
            self.send_response(200); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body); return

        super().do_GET()

    def do_POST(self):
        if self.path == "/hq" or self.path.endswith("/hq"):
            try:
                content_length = int(self.headers.get('Content-Length', 0))
                post_data = self.rfile.read(content_length).decode('utf-8')
                
                # Append client telemetry to the stable host-side log.
                os.makedirs(os.path.dirname(CLIENT_LOG), exist_ok=True)
                with open(CLIENT_LOG, "a", encoding="utf-8") as lf:
                    lf.write(f"=== CLIENT LOG ENTRY ===\n{post_data}\n\n")
                
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Logged successfully at HQ!\n")
                return
            except Exception as e:
                print(f"Error handling HQ log: {e}")
                self.send_response(500)
                self.end_headers()
                return
        self.send_response(444)
        self.end_headers()

handler = lambda *a, **kw: DynamicHandler(*a, directory=directory, **kw)
NoLookupHTTPServer(('0.0.0.0', port), handler).serve_forever()
PYEOF

  echo ">>> Sharing server running in background. Log: $SHARE_LOG"
}

cmd_msg() {
  if (( ! CLIENT_MODE )); then
    echo "Error: Command 'ferry msg' is only available in Client Mode."
    exit 1
  fi
  if [[ $# -lt 1 ]]; then
    echo "Usage: ferry msg <your text message here>"
    exit 1
  fi
  local text="$*"
  echo ">>> Streaming direct text telemetry to Host HQ..."
  # Through stdin, not `--data-binary "$text"`: curl reads a body that starts
  # with @ as a file name, so `ferry msg @notes.txt` sent the file's contents.
  print -rn -- "$text" | _ferry_post_hq
}

cmd_log() {
  if (( ! CLIENT_MODE )); then
    echo "Error: Command 'ferry log' is only available in Client Mode."
    exit 1
  fi
  echo ">>> Streaming stdin log stream directly back to Host HQ..."
  _ferry_post_hq
}

# POST stdin to the host's /hq and say plainly when it did not land. A bare
# `curl -sS` printed "Failed to connect ... Couldn't connect to server" when the
# host's share server was down (seen 2026-10-26: 8095 had been dead for two
# weeks), and exited 0 on a 500, so a lost message looked like a sent one.
_ferry_post_hq() {
  local url="http://$CLIENT_HOST:$CLIENT_SHARE_PORT/hq"
  if [[ -z "$CLIENT_HOST" ]]; then
    echo "Error: ~/.config/ferry/client.json has no \"host\", so there is no Host HQ to send to."
    exit 1
  fi
  local errf body rc=0 code
  errf=$(mktemp "${TMPDIR:-/tmp}/ferry-hq.XXXXXX")
  body=$(curl -sS --connect-timeout 10 -w '\n%{http_code}' -X POST --data-binary @- "$url" 2>"$errf") || rc=$?
  local err; err=$(<"$errf"); rm -f "$errf"
  code=${body##*$'\n'}; body=${body%$'\n'*}
  if (( rc == 0 )) && [[ "$code" == 2* ]]; then
    [[ -n "$body" ]] && print -r -- "$body"
    return 0
  fi
  if (( rc == 0 )); then
    echo "Error: the host's share server answered HTTP $code at $url; the message was NOT saved."
    echo "    On the host, check the share log: \$TMPDIR/ferry-logs/share-$CLIENT_SHARE_PORT.log"
    exit 1
  fi
  local why
  case $rc in
    7)  why="nothing is listening on port $CLIENT_SHARE_PORT" ;;
    6)  why="can't resolve the host name '$CLIENT_HOST'" ;;
    28) why="no answer within 10 s" ;;
    *)  why="curl exit $rc: ${err#curl: }" ;;
  esac
  echo "Error: can't reach the host's share server at $url ($why). The message was NOT sent."
  if (( rc == 7 )); then
    echo "    The share server is probably down. On the host, run:  ferry share"
    echo "    (\`ferry status\` on the host shows it as \"Port $CLIENT_SHARE_PORT (client share)\".)"
  else
    echo "    Check that this laptop can reach the host, and that the host is running:  ferry share"
  fi
  exit 1
}


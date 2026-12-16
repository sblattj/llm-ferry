cmd_serve_hf() {
  if (( CLIENT_MODE )); then
    echo "Error: Command 'ferry serve-hf' is only available on the LLM-Ferry Host Mac."
    exit 1
  fi
  local port=""
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --port) port="$2"; shift 2 ;;
      *)      echo "Unknown option: $1"; exit 1 ;;
    esac
  done
  local hf_port="${port:-$HF_PORT}"
  local hf_log="$LOG_DIR/ferry-hf-$hf_port.log"

  # Free the port if something is already bound there.
  if lsof -nP -iTCP:"$hf_port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo ">>> Port $hf_port already in use. Stopping conflicting listener..."
    lsof -ti tcp:"$hf_port" | xargs kill -9 2>/dev/null || true
    sleep 1
  fi

  echo "================================================================="
  echo "     STARTING HUGGINGFACE PASS-THROUGH PROXY (EXPERIMENTAL)"
  echo "================================================================="
  echo "Proxy port:  $hf_port"
  echo "Clients set: HF_ENDPOINT=http://$MDNS_NAME:$hf_port  (or http://$LAN_IP:$hf_port)"
  echo "Log:         $hf_log"
  echo "================================================================="

  # The trailing "ferry-hf-marker" arg is a stable kill sentinel for `ferry down`;
  # the heredoc only reads argv[1] (the port), so the extra arg is ignored at runtime.
  nohup python3 - "$hf_port" "ferry-hf-marker" <<'PYEOF' > "$hf_log" 2>&1 & disown
import sys, urllib.request, urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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
UPSTREAM = "https://huggingface.co"

class HFProxyHandler(BaseHTTPRequestHandler):
    def _proxy(self, method):
        url = UPSTREAM + self.path
        try:
            req = urllib.request.Request(url, method=method)
            # Forward the headers that matter for auth and ranged/LFS downloads.
            for h in ("Authorization", "User-Agent", "Range", "Accept"):
                v = self.headers.get(h)
                if v:
                    req.add_header(h, v)
            # urllib follows redirects by default — HF redirects LFS blobs to a CDN.
            with urllib.request.urlopen(req, timeout=60) as resp:
                self.send_response(resp.status)
                for k, v in resp.headers.items():
                    if k.lower() in ("transfer-encoding", "connection"):
                        continue
                    self.send_header(k, v)
                self.end_headers()
                if method != "HEAD":
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
        except urllib.error.HTTPError as e:
            self.send_response(e.code)
            self.end_headers()
            try:
                if method != "HEAD":
                    self.wfile.write(e.read())
            except Exception:
                pass
        except Exception as e:
            self.send_response(502)
            self.end_headers()
            try:
                self.wfile.write(("proxy error: %s\n" % e).encode())
            except Exception:
                pass

    def do_GET(self):
        self._proxy("GET")

    def do_HEAD(self):
        self._proxy("HEAD")

    def log_message(self, fmt, *args):
        sys.stderr.write("[ferry-hf] " + (fmt % args) + "\n")

NoLookupHTTPServer(('0.0.0.0', port), HFProxyHandler).serve_forever()
PYEOF

  sleep 1
  if lsof -nP -iTCP:"$hf_port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo ">>> HF proxy is listening on port $hf_port. Stop it with: ferry down"
  else
    echo "WARNING: HF proxy did not come up; check the log: $hf_log"
  fi
}

cmd_serve_proxy() {
  if (( CLIENT_MODE )); then
    echo "Error: Command 'ferry serve-proxy' is only available on the LLM-Ferry Host Mac."
    exit 1
  fi
  local port="" bind_addr="0.0.0.0"
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --port)
        [[ $# -ge 2 && -n "$2" ]] || { echo "Error: --port needs a value"; exit 1; }
        port="$2"; shift 2 ;;
      --bind)
        [[ $# -ge 2 && -n "$2" && "$2" != --* ]] || { echo "Error: --bind needs an address, e.g. --bind 127.0.0.1"; exit 1; }
        bind_addr="$2"; shift 2 ;;
      -h|--help)
        echo "Usage: ferry serve-proxy [--port P] [--bind ADDR]"
        echo "  --port P      listen port (default $PROXY_PORT)"
        echo "  --bind ADDR   listen address: 0.0.0.0 (every network, default), 127.0.0.1"
        echo "                (this host only) or one interface's IP (e.g. a ZeroTier address)"
        return 0 ;;
      *)      echo "Unknown option: $1"; exit 1 ;;
    esac
  done
  local proxy_port="${port:-$PROXY_PORT}"
  local proxy_log="$LOG_DIR/ferry-proxy-$proxy_port.log"

  # Free the port if something is already bound there.
  if lsof -nP -iTCP:"$proxy_port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo ">>> Port $proxy_port already in use. Stopping conflicting listener..."
    lsof -ti tcp:"$proxy_port" | xargs kill -9 2>/dev/null || true
    sleep 1
  fi

  echo "================================================================="
  echo "           STARTING HTTP(S) DOWNLOAD FORWARD PROXY"
  echo "================================================================="
  echo "Proxy port:  $proxy_port"
  echo "Bind:        $bind_addr"
  echo "Routes:      uv/PyPI, huggingface_hub, sherpa-onnx/GitHub, git, curl — anything honoring proxy env vars"
  echo "Log:         $proxy_log"
  echo "================================================================="

  # A general forward proxy: CONNECT tunneling for HTTPS, plain-HTTP forwarding for GET.
  # The trailing "ferry-proxy-marker" arg is a stable kill sentinel for `ferry down`;
  # the heredoc reads argv[1] (the port) and argv[3] (the bind address); the
  # marker stays at argv[2] so `ferry down`'s pattern keeps matching.
  nohup python3 - "$proxy_port" "ferry-proxy-marker" "$bind_addr" <<'PYEOF' > "$proxy_log" 2>&1 & disown
import sys, select, socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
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


PORT = int(sys.argv[1])   # sys.argv[2] == "ferry-proxy-marker" (kill sentinel, unused)
BIND = sys.argv[3] if len(sys.argv) > 3 else "0.0.0.0"


class Proxy(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_CONNECT(self):
        # Establish a raw TCP tunnel to the requested host:port, then pump bytes
        # both ways until either side closes. This is what HTTPS clients use.
        try:
            host, _, port = self.path.partition(":")
            upstream = socket.create_connection((host, int(port or 443)), timeout=30)
        except Exception:
            self.send_error(502)
            return
        self.send_response(200, "Connection established")
        self.end_headers()
        client = self.connection
        # Both sockets stay BLOCKING. select() tells us which side has bytes to
        # read; sendall() then blocks until the other side has taken them. That
        # blocking is the backpressure: a fast upstream (a CDN pushing a
        # multi-GB model file) cannot outrun a slower LAN client. With
        # non-blocking sockets sendall() raises BlockingIOError (EAGAIN) the
        # moment the client's receive buffer fills, and the tunnel used to
        # swallow that and close, so the client saw "peer closed connection
        # without sending complete message body" after ~1 MB.
        client.setblocking(True)
        upstream.settimeout(None)
        peers = {client: upstream, upstream: client}
        open_reads = [client, upstream]
        try:
            while open_reads:
                r, _, _ = select.select(open_reads, [], [], 300)
                if not r:
                    break
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        # EOF on this side: half-close the other side so it
                        # sees the end, but keep relaying the reverse direction
                        # until it also finishes.
                        open_reads.remove(s)
                        try:
                            peers[s].shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        continue
                    peers[s].sendall(data)
        except Exception:
            pass
        finally:
            try:
                upstream.close()
            except Exception:
                pass
            self.close_connection = True

    def do_GET(self):
        # Plain-HTTP forwarding: fetch the absolute URL and relay the response.
        import urllib.request
        try:
            req = urllib.request.Request(self.path, headers=dict(self.headers))
            with urllib.request.urlopen(req, timeout=30) as resp:
                self.send_response(resp.status)
                for k, v in resp.headers.items():
                    if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                        self.send_header(k, v)
                body = resp.read()
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        except Exception:
            self.send_error(502)

    def log_message(self, *a):
        pass


NoLookupHTTPServer((BIND, PORT), Proxy).serve_forever()
PYEOF

  sleep 1
  if lsof -nP -iTCP:"$proxy_port" -sTCP:LISTEN >/dev/null 2>&1; then
    echo ">>> HTTP download proxy is listening on $bind_addr:$proxy_port. Stop it with: ferry down"
    echo ">>> On a client run:  eval \"\$(ferry env --host $MDNS_NAME)\""
  else
    echo "WARNING: HTTP proxy did not come up; check the log: $proxy_log"
  fi
}


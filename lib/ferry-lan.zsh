# ferry lan: policy for keyed LAN peers, on the HOST. Writes the one file the
# front door re-reads on every request (front/ferry_front.py), so a change
# needs no reload:
#   ${FERRY_LAN_FILE:-~/.config/ferry/lan.json}
#   {"peers": "keyed", "allow": ["CIDR or IP", ...], "peer_local_inflight": N}
# Absent file = off. A non-loopback caller must be inside `allow` AND carry a
# device key. This command never prints a key and never touches the bind.

_ferry_lan_file() { print -r -- "${FERRY_LAN_FILE:-$HOME/.config/ferry/lan.json}"; }

_ferry_lan_usage() {
  cat <<'EOF'
ferry lan: keyed LAN peers for the local model (host only).

Usage:
  ferry lan show                    Print the policy, or "off" when there is none.
  ferry lan on --allow CIDR[,CIDR] [--inflight N]
                                    Let non-loopback callers in those ranges use
                                    the local lanes, if they also carry a device
                                    key. --inflight caps peers' concurrent local
                                    requests. Refuses 0.0.0.0/0, ::/0 and
                                    anything wider than /16.
  ferry lan off                     Remove the policy file: back to the behaviour
                                    before lan.json, where any caller that reaches
                                    :8090 is served (the master key, if set, is the
                                    only gate).
  ferry lan --help                  This message.

Mint a peer's key with: ferry keys add <device> --lanes local-orch
--sources <ip> --concurrency 1. The file is read per request: no reload.
EOF
}

# Python helper bodies live in their own functions so the zsh stays readable.
_ferry_lan_show_py() {
  python3 -c '
import json, sys
try:
    d = json.load(open(sys.argv[1]))
except Exception as e:
    print("LAN peers: unreadable (%s); the front refuses every off-box caller until it is fixed or removed (ferry lan off)" % e)
    sys.exit(0)
print("LAN peers: %s" % d.get("peers", "?"))
print("  allow: %s" % ", ".join(str(x) for x in d.get("allow", [])))
if "peer_local_inflight" in d:
    print("  peer_local_inflight: %s" % d["peer_local_inflight"])
' "$1"
}

_ferry_lan_write_py() {
  python3 -c '
import ipaddress, json, os, sys, tempfile
path, allow, inflight = sys.argv[1:4]
out = []
for raw in allow.split(","):
    raw = raw.strip()
    if not raw:
        continue
    try:
        net = ipaddress.ip_network(raw, strict=False)
    except ValueError:
        print("ferry lan on: %r is not an IP or CIDR" % raw, file=sys.stderr)
        sys.exit(2)
    if net.prefixlen < 16:
        print("ferry lan on: refusing %r: an allow entry must be /16 or narrower "
              "(0.0.0.0/0 and ::/0 would open the model to everyone)" % raw, file=sys.stderr)
        sys.exit(2)
    out.append(raw if "/" not in raw else str(net))
if not out:
    print("ferry lan on: --allow listed no entries", file=sys.stderr)
    sys.exit(2)
doc = {"peers": "keyed", "allow": out}
if inflight:
    try:
        n = int(inflight)
        assert n >= 1
    except (ValueError, AssertionError):
        print("ferry lan on: --inflight must be an integer >= 1", file=sys.stderr)
        sys.exit(2)
    doc["peer_local_inflight"] = n
d = os.path.dirname(path) or "."
os.makedirs(d, exist_ok=True)
fd, tmp = tempfile.mkstemp(prefix=".lan.json.", dir=d)
try:
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
except BaseException:
    try:
        os.unlink(tmp)
    except OSError:
        pass
    raise
' "$1" "$2" "$3"
}

cmd_lan() {
  local sub="${1:-}"
  case "$sub" in
    ""|-h|--help)
      _ferry_lan_usage
      [[ -z "$sub" ]] && exit 1
      return 0
      ;;
  esac
  shift
  if [[ "$CLIENT_MODE" == "1" ]]; then
    echo "ferry lan runs on the host (it writes the host's lan.json); this machine is a client." >&2
    exit 1
  fi
  local file; file="$(_ferry_lan_file)"
  case "$sub" in
    show)
      if [[ ! -f "$file" ]]; then
        echo "LAN peers: off (no $file)"
        return 0
      fi
      _ferry_lan_show_py "$file"
      ;;
    on)
      local allow="" inflight="" rc=0
      while [[ $# -gt 0 ]]; do
        case "$1" in
          --allow)      [[ $# -ge 2 ]] || { echo "ferry lan on: --allow needs a value" >&2; exit 2; }
                        allow="$2"; shift 2 ;;
          --allow=*)    allow="${1#--allow=}"; shift ;;
          --inflight)   [[ $# -ge 2 ]] || { echo "ferry lan on: --inflight needs a value" >&2; exit 2; }
                        inflight="$2"; shift 2 ;;
          --inflight=*) inflight="${1#--inflight=}"; shift ;;
          *) echo "ferry lan on: unknown argument '$1' (see: ferry lan --help)" >&2; exit 2 ;;
        esac
      done
      if [[ -z "$allow" ]]; then
        echo "ferry lan on: --allow CIDR[,CIDR] is required (for example --allow 192.0.2.0/24)" >&2
        exit 2
      fi
      _ferry_lan_write_py "$file" "$allow" "$inflight" || rc=$?
      (( rc == 0 )) || exit "$rc"
      echo "LAN peers on: allow ${allow}. Non-loopback callers also need a device key (ferry keys add ... --sources ...)."
      ;;
    off)
      if [[ -f "$file" ]]; then
        rm -f -- "$file"
        echo "LAN peers off: removed $file"
      else
        echo "LAN peers already off (no $file)"
      fi
      ;;
    *)
      echo "ferry lan: unknown subcommand '$sub' (see: ferry lan --help)" >&2
      exit 2
      ;;
  esac
}

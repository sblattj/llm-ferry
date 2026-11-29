# ============================================================================
# Reaching a client's tmux from a phone or tablet (Blink on iOS, over ZeroTier)
#
# `ferry expose-tmux` publishes a client's sshd through the host's relay, and that
# sshd trusts the host's ferry key. A phone is a second identity: `ferry tmux-key`
# adds its PUBLIC key to the trust list on the machine whose sshd it must reach.
#
#   ferry tmux-key add <pubkey|file|->  [--name N] [--system]
#   ferry tmux-key list
#   ferry tmux-key revoke <name|SHA256:fingerprint|pubkey>
#
# Where the trust lives:
#   ~/.config/ferry/tmux-keys    the list (one "type blob ferry-tmux-key:<name>"
#                                per line), read every time the no-sudo sshd starts
#   tmux-sshd/authorized_keys    the no-sudo sshd's file, rewritten on every add and
#                                revoke; sshd reads it per login, so no restart
#   ~/.ssh/authorized_keys       only with --system (the Remote Login sshd). Each
#                                line ferry writes ends in "ferry-tmux-key:<name>",
#                                and revoke removes ONLY such lines; lines you wrote
#                                yourself are never touched, even for the same key.
#
# `ferry advertise` picks the address a phone is told to dial (`ferry status`).
# ============================================================================

TMUX_KEYS_FILE="$HOME/.config/ferry/tmux-keys"

# _tmux_keys_py <action> [args...] — the one implementation of the key store.
_tmux_keys_py() {
  python3 - "$TMUX_KEYS_FILE" "$TMUX_SSHD_DIR/authorized_keys" "$HOME/.ssh/authorized_keys" "$@" <<'PYEOF'
import base64, hashlib, os, re, struct, sys

store_path, sshd_ak, system_ak, action, *args = sys.argv[1:]
MARK = "ferry-tmux-key:"
TYPES = {"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384",
         "ecdsa-sha2-nistp521", "sk-ssh-ed25519@openssh.com",
         "sk-ecdsa-sha2-nistp256@openssh.com"}
NAME = re.compile(r"[A-Za-z0-9._@+-]{1,64}")

def die(msg, rc=1):
    print(f"Error: {msg}")
    sys.exit(rc)

def parse_key(text):
    """One public key line -> (type, blob, comment). Raises ValueError on anything else."""
    lines = [l for l in text.replace("\r", "").split("\n") if l.strip()]
    if len(lines) != 1:
        raise ValueError(f"expected one public key line, got {len(lines)}")
    parts = lines[0].strip().split(None, 2)
    if len(parts) < 2 or parts[0] not in TYPES:
        # An options prefix (command="...", from=...) also lands here: refused.
        raise ValueError("not an OpenSSH public key (want e.g. 'ssh-ed25519 AAAA... name'; "
                         "no options prefix, and not a private key)")
    ktype, blob = parts[0], parts[1]
    try:
        raw = base64.b64decode(blob, validate=True)
        (n,) = struct.unpack(">I", raw[:4])
        inner = raw[4:4 + n].decode()
    except Exception:
        raise ValueError("the key's base64 does not decode")
    if inner != ktype or len(raw) < 4 + n + 16:
        raise ValueError(f"the key body says '{inner}', not '{ktype}'")
    return ktype, blob, (parts[2].strip() if len(parts) > 2 else "")

def fingerprint(blob):
    d = hashlib.sha256(base64.b64decode(blob)).digest()
    return "SHA256:" + base64.b64encode(d).decode().rstrip("=")

def read_lines(path):
    try:
        with open(path) as f:
            return f.read().splitlines()
    except FileNotFoundError:
        return []

def write_atomic(path, lines):
    d = os.path.dirname(path)
    os.makedirs(d, mode=0o700, exist_ok=True)
    tmp = os.path.join(d, f".{os.path.basename(path)}.ferry-tmp")
    with open(tmp, "w") as f:
        f.write("".join(l + "\n" for l in lines))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)

def blob_of(line):
    """The key blob of an authorized_keys line (options-prefixed lines included)."""
    parts = line.split()
    for i, p in enumerate(parts[:-1]):
        if p in TYPES:
            return parts[i + 1]
    return None

def marker_of(line):
    parts = line.split()
    return parts[-1][len(MARK):] if len(parts) >= 3 and parts[-1].startswith(MARK) else None

def load_store():
    out = []
    for line in read_lines(store_path):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        try:
            t, b, c = parse_key(line)
        except ValueError:
            continue
        name = c[len(MARK):] if c.startswith(MARK) else c
        out.append({"type": t, "blob": b, "name": name})
    return out

def save_store(entries):
    write_atomic(store_path, [f"{e['type']} {e['blob']} {MARK}{e['name']}" for e in entries])

def render_sshd(hostkey=None):
    """Rewrite the no-sudo sshd's authorized_keys: its non-ferry-tmux-key lines (the
    host's ferry key) + every stored key. Only when that sshd has been set up here,
    or when the caller hands the host key (sshd start)."""
    if hostkey is None:
        if not os.path.exists(sshd_ak):
            return False
        base = [l for l in read_lines(sshd_ak) if l.strip() and marker_of(l) is None]
    else:
        base = [hostkey]
    write_atomic(sshd_ak, base + [f"{e['type']} {e['blob']} {MARK}{e['name']}" for e in load_store()])
    return True

def system_lines():
    return read_lines(system_ak)

if action == "render":
    render_sshd(args[0])
    sys.exit(0)

if action == "add":
    src, name, system = None, None, False
    words = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--name":
            if i + 1 >= len(args):
                die("--name needs a value")
            name = args[i + 1]; i += 2; continue
        if a == "--system":
            system = True; i += 1; continue
        words.append(a); i += 1
    if not words:
        die("give the public key: a file (~/.ssh/blink.pub), the key text in quotes, or - for stdin")
    if words == ["-"]:
        # The heredoc is python's stdin, so the shell read ours into the environment.
        text = os.environ.get("FERRY_TMUX_KEY_STDIN", "")
    elif len(words) == 1 and os.path.isfile(os.path.expanduser(words[0])):
        p = os.path.expanduser(words[0])
        if os.path.getsize(p) > 16384:
            die(f"{p} is too big to be a public key")
        text = open(p).read()
        if "PRIVATE KEY" in text:
            die(f"{p} is a PRIVATE key. Give the .pub file (Blink: Keys > your key > Copy Public Key)")
    else:
        text = " ".join(words)   # an unquoted `add ssh-ed25519 AAAA... name` arrives as words
    try:
        ktype, blob, comment = parse_key(text)
    except ValueError as e:
        die(str(e))
    if comment.startswith(MARK):
        comment = comment[len(MARK):]
    if name is None:
        name = re.sub(r"[^A-Za-z0-9._@+-]", "-", comment)[:64].strip("-") or ""
        name = name or "key-" + re.sub(r"[^A-Za-z0-9]", "", fingerprint(blob)[7:])[:10]
    if not NAME.fullmatch(name):
        die(f"--name '{name}' must match [A-Za-z0-9._@+-], 1 to 64 characters")
    fp = fingerprint(blob)
    entries = load_store()
    same = [e for e in entries if e["blob"] == blob]
    clash = [e for e in entries if e["name"] == name and e["blob"] != blob]
    if same:
        print(f"Already trusted: {same[0]['name']} ({fp}); nothing changed in {store_path}")
    elif clash:
        die(f"the name '{name}' already belongs to another key ({fingerprint(clash[0]['blob'])}); "
            "pass --name to pick another")
    else:
        entries.append({"type": ktype, "blob": blob, "name": name})
        save_store(entries)
        print(f"Trusted {name} ({ktype} {fp}) in {store_path}")
    use = same[0]["name"] if same else name
    if render_sshd():
        print(f"    The no-sudo sshd's {sshd_ak} is updated; it applies to the next login, no restart.")
    else:
        print("    The no-sudo sshd ('ferry expose-tmux') picks it up when it next starts.")
    if system:
        lines = system_lines()
        hit = [l for l in lines if blob_of(l) == blob]
        if any(marker_of(l) is not None for l in hit):
            print(f"    Already in {system_ak} (a ferry-tmux-key line); nothing changed there.")
        elif hit:
            print(f"    Already in {system_ak} on a line ferry did not write; left alone"
                  " (revoke will not remove it either).")
        else:
            write_atomic(system_ak, lines + [f"{ktype} {blob} {MARK}{use}"])
            print(f"    Added to {system_ak} for the Remote Login sshd, as one line ending"
                  f" '{MARK}{use}'.")
    sys.exit(0)

if action == "list":
    entries = load_store()
    sys_lines = system_lines()
    marked_sys = {blob_of(l): marker_of(l) for l in sys_lines if marker_of(l) is not None}
    live = {blob_of(l) for l in read_lines(sshd_ak)}
    if not entries and not marked_sys:
        print("No extra tmux keys trusted (the host's ferry key is always trusted by the no-sudo sshd).")
        print("Add one: ferry tmux-key add ~/path/to/key.pub")
        sys.exit(0)
    print(f"{'NAME':<24} {'FINGERPRINT':<52} TRUSTED BY")
    for e in entries:
        where = ["no-sudo sshd" + ("" if e["blob"] in live or not os.path.exists(sshd_ak) else " (on next start)")]
        if e["blob"] in marked_sys:
            where.append("system sshd")
        print(f"{e['name']:<24} {fingerprint(e['blob']):<52} {', '.join(where)}")
    stored = {e["blob"] for e in entries}
    for b, n in marked_sys.items():
        if b not in stored and b:
            print(f"{n:<24} {fingerprint(b):<52} system sshd only")
    sys.exit(0)

if action == "revoke":
    if len(args) == 0:
        die("revoke what? a name, a SHA256: fingerprint, or the public key")
    target = " ".join(args).strip()
    tblob = None
    if os.path.isfile(os.path.expanduser(target)):
        target = open(os.path.expanduser(target)).read().strip()
    try:
        tblob = parse_key(target)[1]
    except ValueError:
        pass

    def matches(blob, name):
        return blob == tblob or name == target or fingerprint(blob) == target

    entries = load_store()
    keep = [e for e in entries if not matches(e["blob"], e["name"])]
    gone = [e for e in entries if matches(e["blob"], e["name"])]
    blobs = {e["blob"] for e in gone}
    sys_lines = system_lines()
    sys_keep, sys_gone, sys_foreign = [], [], []
    for l in sys_lines:
        b, m = blob_of(l), marker_of(l)
        if b is None:
            sys_keep.append(l)
            continue
        if m is not None and (b in blobs or matches(b, m)):
            sys_gone.append(l)
            blobs.add(b)
            continue
        if m is None and b in blobs:
            sys_foreign.append(l)
        sys_keep.append(l)
    if not gone and not sys_gone:
        die(f"no ferry tmux key matches '{target}' (see 'ferry tmux-key list')")
    if gone:
        save_store(keep)
    for e in gone:
        print(f"Revoked {e['name']} ({fingerprint(e['blob'])}) from {store_path}")
    if render_sshd():
        print(f"    The no-sudo sshd's {sshd_ak} is updated: new logins with it are refused now."
              " An ssh session already open stays open until it ends.")
    if sys_gone:
        write_atomic(system_ak, sys_keep)
        print(f"    Removed {len(sys_gone)} ferry-tmux-key line(s) from {system_ak}.")
    if sys_foreign:
        print(f"    NOTE: {system_ak} still holds this key on {len(sys_foreign)} line(s) ferry did not"
              " write; remove those yourself if it should be refused there too.")
    sys.exit(0)

die(f"unknown action '{action}'")
PYEOF
}

cmd_tmux_key() {
  local action="${1:-}"
  [[ $# -gt 0 ]] && shift
  case "$action" in
    add|list|revoke)
      local rc=0 _stdin=""
      if [[ "$action" == add && "${@[(Ie)-]}" -gt 0 ]]; then
        _stdin="$(head -c 16384)"
      fi
      FERRY_TMUX_KEY_STDIN="$_stdin" _tmux_keys_py "$action" "$@" || rc=$?
      return $rc ;;
    ""|-h|--help|help)
      echo "Usage: ferry tmux-key add <pubkey-file | \"ssh-ed25519 AAAA... name\" | -> [--name N] [--system]"
      echo "       ferry tmux-key list"
      echo "       ferry tmux-key revoke <name | SHA256:fingerprint | pubkey>"
      echo "Run it on the machine whose sshd the key must reach (the CLIENT that runs 'ferry expose-tmux')."
      echo "  add       trust another key (a phone's Blink key) besides the host's ferry key. Kept in"
      echo "            $TMUX_KEYS_FILE; the no-sudo sshd applies it at once, and on every start"
      echo "  --name N  a label for list/revoke [default: the key's comment]"
      echo "  --system  also add it to ~/.ssh/authorized_keys for the Remote Login sshd, as one line"
      echo "            ending 'ferry-tmux-key:<name>' (revoke removes only lines with that marker)"
      echo "  list      the trusted keys and which sshd trusts each"
      echo "  revoke    stop trusting a key: new logins are refused at once; open sessions stay"
      echo "The phone then dials the host: 'ferry status' on the host prints the ssh line."
      [[ -z "$action" ]] && return 1
      return 0 ;;
    *) echo "Unknown 'ferry tmux-key' action: $action (add, list or revoke)"; exit 1 ;;
  esac
}

# cmd_advertise — show or save which address the phone lines in `ferry status` use.
cmd_advertise() {
  local choice="${1:-}"
  case "$choice" in
    -h|--help)
      echo "Usage: ferry advertise [auto | lan | zerotier | <IPv4>]"
      echo "  Which host address 'ferry status' hands a phone (the Blink/iOS ssh line)."
      echo "  auto      the first private address, the same one 'Host active LAN IP' shows [default]"
      echo "  lan       this host's LAN address, never ZeroTier, a VM bridge or a tunnel"
      echo "  zerotier  its ZeroTier address (a zt* or feth<N> interface; FERRY_ZT_IFACE names another)"
      echo "  <IPv4>    exactly that address"
      echo "  With no argument: print the saved choice and what it resolves to now."
      echo "  Saved in $ADVERTISE_FILE; FERRY_ADVERTISE or 'ferry status --advertise X' override it per run."
      return 0 ;;
    "")
      local c ip rc=0
      c="$(_ferry_advertise_choice)"
      ip="$(_ferry_resolve_addr "$c")" || rc=$?
      if (( rc == 0 )); then
        echo "advertise: $c -> $ip"
      else
        echo "advertise: $c -> unresolved ($ip)"
      fi
      local z l
      z="$(detect_zerotier_ip)" || z="none"
      l="$(detect_lan_only_ip)" || l="none"
      echo "  lan: $l   zerotier: $z"
      return $rc ;;
  esac
  if [[ "$choice" == "0.0.0.0" ]]; then
    echo "Error: 0.0.0.0 is not an address a phone can dial"
    exit 1
  fi
  local ip rc=0
  ip="$(_ferry_resolve_addr "$choice")" || rc=$?
  if (( rc != 0 )) && [[ "$choice" != lan && "$choice" != zerotier && "$choice" != zt ]]; then
    echo "Error: $ip"
    exit 1
  fi
  mkdir -p "${ADVERTISE_FILE:h}"
  if [[ "$choice" == "auto" ]]; then
    rm -f "$ADVERTISE_FILE"
  else
    print -r -- "$choice" > "$ADVERTISE_FILE"
  fi
  if (( rc == 0 )); then
    echo "advertise: $choice -> $ip  (saved; 'ferry status' uses it)"
  else
    echo "advertise: $choice saved, but it does not resolve right now: $ip"
  fi
}

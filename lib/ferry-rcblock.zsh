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

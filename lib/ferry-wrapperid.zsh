# The claude-ferry and codex-ferry wrappers look up who they are when they RUN.
#
# ~/.zshrc is often shared between machines through a dotfiles repo, so a block
# in it must not hold this machine's name or key: every machine would then call
# itself by the same name, and the key would be in git. Both come from ferry's
# own files on the machine the wrapper runs on:
#
#   name  client.json's `name`, else the short hostname in lower case; `host`
#         when there is no client.json (the front door knows its own machine by
#         that name). The rule CLIENT_NAME follows in lib/ferry-core.zsh.
#   key   ~/.config/ferry/<tool>.key when `ferry <tool> --key K` wrote one, else
#         client.json's api_key, else its master_key, else 'local'.
#
# A file that is missing means the default. One that is there but can't be read
# stops the wrapper: it must not fall back to another name or key.

# Print the lookup function for a block: _ferry_wrapper_lookup <function> <tool>.
# It sets ferry_name and ferry_key, which the calling wrapper declares local.
_ferry_wrapper_lookup() {
  local fn
  fn=$(cat <<'EOF'
# Sets ferry_name and ferry_key from ~/.config/ferry on THIS machine, so this
# file holds neither and can be shared between machines.
__FERRY_ID_FN__() {
  emulate -L zsh
  local conf="$HOME/.config/ferry/client.json" own="$HOME/.config/ferry/__FERRY_ID_TOOL__.key"
  local out nl=$'\n'
  ferry_name=host ferry_key=local
  if [[ -e "$conf" || -L "$conf" ]]; then
    out=$(command python3 -I -c '
import json, sys
try:
    with open(sys.argv[1], encoding="utf-8") as f:
        c = json.load(f)
    name, key = c.get("name") or "", c.get("api_key") or c.get("master_key") or "local"
    if not (name + key).isprintable():
        raise ValueError
except Exception as e:
    why = e.strerror if isinstance(e, OSError) else "it is damaged"
    sys.exit("ferry: cannot use %s: %s. Fix it or run the client setup again." % (sys.argv[1], why))
sys.stdout.reconfigure(encoding="utf-8")
print(name)
print(key)
' "$conf") || return 1
    ferry_name="${out%%${nl}*}" ferry_key="${out#*${nl}}"
    [[ -n "$ferry_name" ]] || ferry_name="${(L)$(command hostname -s 2>/dev/null)}"
  fi
  if [[ -e "$own" || -L "$own" ]]; then
    { ferry_key=$(<"$own") } 2>/dev/null
    if [[ -z "$ferry_key" ]]; then
      print -u2 -r -- "ferry: cannot read a key from $own. Run: ferry __FERRY_ID_TOOL__"
      return 1
    fi
  fi
}
EOF
)
  fn="${fn//__FERRY_ID_FN__/$1}"
  print -r -- "${fn//__FERRY_ID_TOOL__/$2}"
}

# Keep a key given with --key where only this user can read it:
# _ferry_wrapper_save_key <tool> <key>. No key, or the one the wrapper finds
# anyway, removes the file, so a later change in client.json is followed.
# (client-reset.sh passes client.json's own key as --key on every update.)
_ferry_wrapper_save_key() {
  local file="$HOME/.config/ferry/$1.key" key="$2"
  if [[ -z "$key" || "$key" == "${CLIENT_MASTER_KEY:-local}" ]]; then
    rm -f "$file" && return 0
  else
    # print is a builtin: the key is in no process's arguments.
    ( umask 077
      mkdir -p "${file:h}" && print -rn -- "$key" >| "$file.tmp" \
        && chmod 600 "$file.tmp" && mv -f "$file.tmp" "$file" ) && return 0
  fi
  echo "    ERROR: could not update $file." >&2
  return 1
}

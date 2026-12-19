
# Banner Help
#
# `usage` prints the whole banner and EXITS 0 (cmd_down and the dispatcher's
# unknown-command arm rely on the exit). `_ferry_usage_text` is the same banner
# without the exit, so `_ferry_usage_section` can cut one command's entry out of
# it for `ferry <cmd> --help` / `ferry help <cmd>`.
usage() {
  _ferry_usage_text
  exit 0
}

# Print ONE command's entry from the banner: the line `  <cmd>` (two-space
# indent, then the name, then a space or end of line) plus every deeper-indented
# continuation line under it. `expose` does not match `expose-vnc` because the
# name must be followed by a space or the end of the line. `up` also gets its
# "Options for 'up':" block, which is where its flags are documented.
# Prints nothing and returns 1 when the banner has no entry for <cmd>.
_ferry_usage_section() {
  local cmd="$1" out
  out="$(_ferry_usage_text | awk -v cmd="$cmd" '
    function is_entry(l) { return l ~ /^  [^ ]/ }
    {
      if (inopts) {
        if ($0 ~ /^$/) { inopts = 0; next }
        print; next
      }
      if (grab) {
        if ($0 ~ /^   / && !is_entry($0)) { print; next }
        grab = 0
      }
      if ($0 == "Commands:") { incmds = 1; next }
      if ($0 == "Options for '"'"'up'"'"':") {
        incmds = 0
        if (cmd == "up") { print ""; print; inopts = 1 }
        next
      }
      if (incmds && is_entry($0)) {
        name = substr($0, 3); sp = index(name, " ")
        if (sp) name = substr(name, 1, sp - 1)
        if (name == cmd) { print; grab = 1; next }
      }
    }')" || true
  [[ -n "$out" ]] || return 1
  print -r -- "$out"
  print -r -- ""
  print -r -- "(All commands: ferry --help)"
}

_ferry_usage_text() {
  cat <<EOF
LLM-Ferry CLI (ferry) — Decoupled Local AI LAN sharing & Cloud proxying.

Usage:
  ferry <command> [options]

Commands:
  install            Install uv, litellm, and link globally (+ mlx-vlm on macOS)
                        ferry install [--with-local]   # --with-local: also download the ~16 GB
                                                       local MLX model (or set FERRY_LOCAL=1)
  up                 [Host] Start the cloud lanes (default) or, on opt-in, the local GPU lanes too
                        ferry up [--with-local]   # --with-local (or FERRY_LOCAL=1) adds the 3 MLX lanes
  down               [Host] Stop all running servers (local, cloud, sharing)
                        ferry down [--port P]   # --port P: stop ONLY the ferry proxy on :P
  reload             [Host] Restart ONLY the litellm front door (re-reads the
                       route config); the GPU lanes stay warm. The fast path for
                       editing ~/.config/ferry/litellm.yaml.
  reload-local       [Host] Restart ONLY the local model's on-demand supervisor
                       (re-reads LOCAL_ORCH_* from ferry-core.zsh and
                       ~/.config/ferry/secrets.env); the front door and the cloud
                       lanes stay up. Waits, bounded, until nothing is in flight.
                       With LOCAL_EXTRA_MODELS set it restarts their supervisors too.
  local-models       [Host] List the local models (local-orch and LOCAL_EXTRA_MODELS):
                       lane, model, port, GB estimate, loaded or not, and the shared
                       memory budget. One local model is loaded at a time.
                       Probes only; never loads a model.
                       [--yaml] prints the route-config stanzas for the extra lanes
                       and the local-<LOCAL_ORCH_NAME> alias (edits nothing).
  status             [Dual] Show server listeners, active models, and client test commands
                       [--advertise auto|lan|zerotier|IPv4] picks the Blink/iOS ssh line address
  update             [Dual] Catch this machine up. Detects host vs client from
                       ~/.config/ferry/client.json and runs that role's reset:
                       a host rebuilds from its checkout, a client re-pulls
                       the CLI from its host
                       ferry update [--full] [--host|--client] [--dry-run]
  migrate            [Client] Promote THIS machine from a client into a host:
                       ensure a repo checkout (clone if needed), carry the master
                       key forward, seed the route config, provision host deps,
                       archive the client profile, and bring the endpoint up local
                       ferry migrate [--dir PATH] [--repo URL] [--full] [--pull] [--dry-run] [--yes]
  dash               [Host] Live dashboard for the route proxy
                       ferry dash [--open] [--port P] [--ferry URL]   # lightweight stdlib page (localhost:8091)
                       ferry dash --grafana [--open]                  # full Grafana+VictoriaMetrics stack (localhost:3001)
                       ferry dash --grafana --down                    # stop the Grafana stack
  share              [Host] Expose client-bootstrap.sh over LAN for other laptops to curl
  msg <text>         [Client] Send a direct text message to host's ~/.config/ferry/client_logs.txt
  log                [Client] Pipe stdin log stream directly back to host
  inbox              [Host] Read what clients sent — dated and attributed where the
                       share log still has the receipt
                       ferry inbox [-n N] [-f] [--all] [--path]
  relay              [Host] Accept reverse-expose registrations so a client can
                       publish one of ITS local ports through this host
                       ferry relay [--port P] [--bind LIST] [--token] [--foreground]
                       --bind LIST: comma-separated IPv4s, lan, zerotier (e.g. lan,zerotier); remembered
  advertise          [Host] Which address 'ferry status' hands a phone for its ssh line
                       ferry advertise [auto|lan|zerotier|IPv4]
  autostart          [Host] Survive a reboot: install a launchd LaunchAgent that runs
                       'ferry boot' at login (endpoint, share server, relay)
                       ferry autostart install [--quiet] [--dry-run] | uninstall | status
  boot               [Host] What the LaunchAgent runs: start whatever is not listening
                       ferry boot [--dry-run]
  forwarder          [Client, macOS] Relay 127.0.0.1 to the host through a launchd job
                       (Apple's perl), for tools Local Network privacy blocks from the LAN
                       ferry forwarder install [--listen 127.0.0.1:PORT] [--target HOST:PORT] [--dry-run] [--quiet]
                       ferry forwarder uninstall | status | detect
  expose <port>      [Client] Publish 127.0.0.1:<port> from the host, dialling only
                       outbound — for a laptop that cannot accept inbound at all
                       ferry expose <port> [--as PUBLIC] [--host H] [--reconnect] [--token -]
  expose-vnc         [Client] Publish this machine's VNC server (5900) through the host,
                       tagged so 'ferry serve-vnc' can show it in a browser
                       ferry expose-vnc [--local PORT] [--as PUBLIC] [--host H] [--port P] [--token -]
  expose-tmux        [Client] Publish an sshd through the host so the host can tmux in:
                       the system one on 22 if Remote Login is on, else a no-sudo sshd of
                       its own that trusts only the host's ferry key
                       ferry expose-tmux [--user-sshd|--system-sshd|--local PORT] [--as PUBLIC] [--host H] [--port P] [--no-reconnect] [--token -]
  tmux-key           [Client] Trust another ssh key (a phone's Blink key) for expose-tmux's sshd
                       ferry tmux-key add <pubkey|file|-> [--name N] [--system] | list | revoke <name|fp|key>
  env                [Client] Emit shell exports so downloads route via the host proxy
                       eval "\$(ferry env --host H)"  [--proxy-port P] [--hf-port P2] [--write]
  opencode           [Client] Auto-wire opencode to route through the host (detects served models)
                        ferry opencode [--host H] [--port P] [--config PATH] [--model M] [--small-model SM] [--super] [--no-default]
                        ferry opencode [--tui-config PATH | --no-tui-config] [--keep-cache] [--no-install] [--no-forwarder]
  claude             [Dual] Wire Claude Code to the ferry endpoint: installs the
                       claude-ferry / claude-ferry-local wrappers (cloud: heavy/flash,
                       local: local-orch/local-sub) and records the lane map
                        ferry claude [--host H] [--port P] [--wrappers]
  auth-claude        [Dual] Claude Pro/Max subscription OAuth (browser PKCE)
                        ferry auth-claude login | status | refresh | logout [--force]
  auth-copilot       [Host] GitHub Copilot subscription sign-in for github_copilot/* lanes
                        ferry auth-copilot login | import | status | refresh | models | logout
  cline              [Dual] Point Cline (VS Code) at this ferry host: writes
                       the ~/.cline provider config (openai-compatible lane)
                        ferry cline [--host H] [--port P] [--key K] [--model LANE] [--data-dir DIR] [--keep N]
  codex              [Dual] Wire the OpenAI Codex CLI to the ferry endpoint: installs the
                       codex-ferry / codex-ferry-flash wrappers
                       (-c overrides; ~/.codex untouched) and records the lane map
                        ferry codex [--host H] [--port P] [--key K] [--wrappers]
  prime              [Dual] Point Prime Agent at this ferry host: adds a 'ferry'
                       provider to its models.json (openai-completions lanes)
                        ferry prime [--host H] [--port P] [--key K] [--model LANE] [--agent-dir DIR] [--keep N]
  agents             [Dual] List the agentic coding CLIs ferry can wire (issue #3)
                       and which are installed / wired on this machine
                        ferry agents [--list | --installed]
  pi | omp | gemini | qwen | openhands | interpreter | goose | aider |
  codewhale | reasonix | crush | kilo | kimi | copilot
                     [Dual] Wire that CLI to this ferry host without touching
                       its own config: a <client>-ferry wrapper (or one 'ferry'
                       provider entry), key in ~/.config/ferry/agents.key (0600)
                        ferry <client> [--host H] [--port P] [--key K] [--model LANE]
                        ferry <client> --unwire [--dry-run]
  fleet              [Dual] Read or switch which fleet (routing set) bare lane
                       names resolve to
                        ferry fleet ls | show | use <fleet> [--default] | use --clear
  keys               [Host] Per-device client keys: mint, list, revoke, and
                       limit (lanes, requests/min, monthly token budget)
                        ferry keys add <name> | list | revoke <name> | set <name> ...
  lan                [Host] Let keyed devices from named LAN ranges use the local model
                       (off by default; the master key and loopback are unchanged)
                        ferry lan show | on --allow CIDR[,CIDR] [--inflight N] | off
  help [command]     Show this banner, or one command's usage. Every command
                       also answers -h/--help WITHOUT running (ferry reload --help
                       only prints help); 'dash' forwards --help to its script

Ferrying models & files across the LAN:
  offer <path>...    [Host] Record files/dirs in ~/.config/ferry/offered.json for clients to fetch
                       [--as NAME] names the next path (default: its basename); a name
                       already offered for a different path is refused unless --replace
                       [--deref|--no-deref] pins symlink handling (default: follow, except
                       inside a .app, whose signature seals its symlinks)
                       --selftest offers a tiny fixture (file, symlink tree, signed .app)
  pull <model-id>    [Client] Pull a model from the host's local HF cache
                       [--host H] [--port P] [--transport http|hf|nc] [--to DIR]
                       http (default): stream+untar from the share server
                       hf:  download THROUGH the host's 'ferry serve-hf' proxy (EXPERIMENTAL)
                       nc:  listen for a netcat push (then run 'ferry send' on the host)
  get <name>         [Client] Fetch an offered file/dir  [--host H] [--port P] [--to DIR]
  receive            [Client] Listen for a netcat tar stream  [--port P] [--to DIR]
  send <path> <cli>  [Host] Push a file/dir to a listening client  [--port P]
  serve-hf           [Host] Start EXPERIMENTAL HuggingFace pass-through proxy [--port P] (default $HF_PORT)
  serve-proxy        [Host] Start a general HTTP(S) forward proxy for client downloads [--port P] [--bind ADDR] (default $PROXY_PORT on 0.0.0.0)
  tmux [client]      [Host] Attach a tmux session on a client that ran 'ferry expose-tmux'
                       (ssh through the relay, offering the host's ferry key from 'ferry relay')
                       ferry tmux [CLIENT] [--list] [--session NAME] [--user U] [--dir PATH] [--print]
                       --dir PATH: where a NEW session starts (tmux -c; ~ = the client's home; ignored when attaching)
  serve-vnc          [Host] Serve the browser VNC viewer for ports published with
                       'ferry expose-vnc' [--port P] [--bind ADDR] [--foreground] [--fetch] (default $VNC_PORT)

Encrypted transfer over an UNTRUSTED channel (no LAN required):
  drop <file>|-      [Dual] Encrypt to a self-contained .ferrydrop blob + print a fresh
                       passphrase. Move the blob however you like; it is safe on a
                       channel ferry does not trust. Send the passphrase separately.
                       ferry drop <file> [--to PATH]
                       ferry drop --msg "text" [--to PATH]
  pickup <blob>      [Dual] Verify and decrypt a .ferrydrop blob
                       ferry pickup <blob> [--to PATH] [--pass-file FILE]

Options for 'up':
  (no flags)         The CLOUD lanes only (:$PORT). The two local GPU lanes below
                       (local-orch, local-sub: one ~16 GB Inkling server, loaded on
                       the first request and unloaded after FERRY_LOCAL_IDLE_SECS,
                       default 300, idle) are OFF unless you opt in: --with-local / -a / --all / --stack, or
                       FERRY_LOCAL=1 (shell or ~/.config/ferry/secrets.env), which
                       makes a no-flag 'ferry up' the full stack. THE FULL STACK is
                       all eight lanes on one endpoint (:$PORT):
                       heavy        cloud  GPT-6 Astra (ChatGPT subscription), Sol fallback
                       medium       cloud  GPT-5.6 Terra (ChatGPT subscription), OpenRouter Terra fallback
                       flash        cloud  GPT-5.6 Luna (OpenRouter), Gemini/Terra fallbacks
                       super-flash  cloud  Gemini Flash Latest (OpenRouter), Gemini-only; no model fallback
                       schematron   cloud  HTML→JSON extraction (OpenRouter schematron-v2-turbo);
                                             temperature 0, no fallback
                       schematron-cloud  cloud  the same model, kept as a lane for v1.36.0 clients
                       local-orch   GPU    $LOCAL_MODEL_ORCH
                       local-sub    GPU    the same server as local-orch (one model, two names)
                     The GPU lanes share one internal port, $LOCAL_ORCH_PORT;
                     clients only ever address :$PORT and pick a lane by name.
  -a, --all, --stack, --with-local
                     The FULL STACK: cloud lanes + the two local GPU lanes
                       (explicit opt-in; same as a no-flag 'ferry up' when FERRY_LOCAL=1)
  -l, --local, --local-orch
                     Launch ONLY the local orchestrator lane ($LOCAL_MODEL_ORCH)
                       [macOS / Apple Silicon only]
  -s, --sub, --local-sub
                     Same as --local-orch: one $LOCAL_MODEL_ORCH server backs both names
                       [macOS / Apple Silicon only]
  -o, --orch         Alias of --local-orch.
  -c, --cloud        Proxy to default cloud model ($DEFAULT_CLOUD_MODEL)
  -m, --model <id>   Proxy directly to any specific LiteLLM cloud model string
  -r, --route        Serve only the CLOUD lanes (orch + flash) from the litellm config
                        Uses ~/.config/ferry/litellm.yaml (seeded from template on first run)
   --schematron      Serve ONLY the schematron extraction lane, on its OWN door
                        (default :$SCHEMATRON_PORT): a filtered copy of the route
                        config with just the schematron deployment, so a scraper
                        workload runs alongside the main stack without touching :$PORT.
                        The lane runs off-box, so this door needs no GPU.
   -i, --interactive  Interactive lane/model selection catalog. If the Gemini list is
                        unavailable it falls back to the CLOUD lanes, never a local lane
  -p, --port <port>  Override listening port [default: $PORT]

Examples:
  ferry up             # Cloud lanes only on :$PORT (no GPU weights resident); FERRY_LOCAL=1 = full stack
  ferry up --with-local # The full stack: cloud lanes + local-orch + local-sub on :$PORT
  ferry up --route     # Cloud lanes only, explicitly (same as the no-flag default)
  ferry up --schematron # The extraction lane alone, on its own door (:$SCHEMATRON_PORT)
  ferry up --local-sub # Just the local Inkling lane (same as --local-orch), alone on :$PORT
  ferry up -i          # Interactive catalog (query Gemini's live model list)
  ferry dash --open    # Open the live route-proxy dashboard in your browser
  ferry status         # Per-lane health, memory, and served lane names
  ferry msg "hello"    # Sends telemetry message back to the host Mac
  cat err.log | ferry log  # Stream errors back to host Mac
EOF
}

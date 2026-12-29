<h1 align="center">llm-ferry 🛥️</h1>

<p align="center">
  <b>Turn one Mac into a private AI gateway for your whole LAN.</b><br>
  Serve your cloud API keys <i>and</i> local GPU models to every device — from one OpenAI-compatible endpoint.<br>
  <b>Keys never leave the host. Clients join with one <code>curl</code>.</b>
</p>

<p align="center">
  <a href="https://github.com/sblattj/llm-ferry/stargazers"><img alt="Stars" src="https://img.shields.io/github/stars/sblattj/llm-ferry?style=social"></a>
  <a href="https://github.com/sblattj/llm-ferry/releases"><img alt="Latest release" src="https://img.shields.io/github/v/tag/sblattj/llm-ferry?sort=semver&label=release&color=0aa"></a>
  <a href="https://github.com/sblattj/llm-ferry/commits/main"><img alt="Last commit" src="https://img.shields.io/github/last-commit/sblattj/llm-ferry"></a>
  <a href="https://github.com/sblattj/llm-ferry/issues"><img alt="Open issues" src="https://img.shields.io/github/issues/sblattj/llm-ferry"></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue.svg"></a>
  <img alt="Platform" src="https://img.shields.io/badge/platform-macOS%20·%20Linux-lightgrey.svg">
  <img alt="Runtime" src="https://img.shields.io/badge/runtime-zsh%20+%20python3%20stdlib-success.svg">
  <img alt="API" src="https://img.shields.io/badge/API-OpenAI--compatible-412991.svg">
</p>

<p align="center"><img src="docs/demo.gif" alt="llm-ferry terminal workflow demo" width="760"></p>

<p align="center">
  <a href="docs/signal-studio.md"><img src="docs/images/signal-studio-desktop.png" alt="Signal Studio desktop: searchable model library, editable fallback routes, and route overview" width="1100"></a><br>
  <sub><b>Signal Studio</b> — build fallback routes, preview changes, and follow live requests. Actual dashboard capture with synthetic demonstration data.</sub>
</p>

<p align="center"><b>Design your fallback routes once — reach them from any screen.</b></p>
<table align="center">
  <tr>
    <td><img src="docs/images/signal-studio-ipad.png" alt="Signal Studio on iPad: drag fallback hops between ordered chains" width="520"></td>
    <td><img src="docs/images/signal-studio-mobile.png" alt="Signal Studio on phone: tap to edit a route from anywhere on the LAN" width="200"></td>
  </tr>
  <tr>
    <td align="center"><sub>Drag fallback hops between ordered chains — tablet layout.</sub></td>
    <td align="center"><sub>Reroute a model from the couch — phone layout.</sub></td>
  </tr>
</table>

<p align="center">
  <img src="docs/images/signal-studio-metrics.png" alt="Live request stream: per-request first-text latency, token counts, throughput, and the fallback hop each request walked" width="900"><br>
  <sub><b>Every request, accounted for.</b> First-text latency, in/out/reasoning tokens, and throughput per call — and when a lane degrades, you watch it light the next hop instead of erroring.</sub>
</p>

You have a strong Mac. You have other laptops. You have a drawer full of API keys copied onto every device. **llm-ferry** collapses all of that into one host: it runs models on your Mac's GPU (via [MLX](https://github.com/ml-explore/mlx)) **and/or** proxies to cloud providers behind the host's own keys, then exposes a single standard **OpenAI-compatible** API (`/v1/chat/completions`, `/v1/models`) that any laptop, editor, or device on the LAN can point at. One command on the host, one `curl | zsh` on each client, and everyone's tools just work — with the API keys staying on exactly one machine.

It goes further than serving inference: it can **ferry whole models and files** from the host to clients and **route a client's downloads through the host** — all over your private LAN.

## By the numbers

- **97 GB → 56 GB peak GPU** and **~60% faster decode** — the KV-cache governor, measured on a 128 GB M5 Max during a 121k-token agentic session (idle retained memory fell 57 GB → 35 GB).
- **Eight lanes, one endpoint** — local GPU *and* cloud models behind a single OpenAI-compatible API, each lane with strict named fallback chains.
- **Zero heavyweight dependencies** — a single-file CLI built from `zsh` + `python3` **standard library**; `litellm`/`mlx` arrive via `uv` only when you actually serve inference.

## Contents

- [Is this for you?](#is-this-for-you)
- [Why not just…?](#why-not-just)
- [Features](#features)
- [Quickstart](#quickstart)
- [Agentic coding CLIs](#agentic-coding-clis)
- [Recent releases](#recent-releases)
- [The stack — eight lanes on one endpoint](#the-stack--eight-lanes-on-one-endpoint)
- [Fleets](#fleets)
- [The local GPU lanes](#the-local-gpu-lanes)
- [Dashboards & observability](#dashboards--observability)
- [Encrypted transfer off the LAN](#encrypted-transfer-off-the-lan--ferry-drop--ferry-pickup)
- [Ports](#ports)
- [Ferrying models & files across the LAN](#ferrying-models--files-across-the-lan)
- [Route a client's downloads through the host](#route-a-clients-downloads-through-the-host)
- [Survive a reboot (host autostart)](#survive-a-reboot-host-autostart)
- [Tools on a Mac client can't reach the host (localhost forwarder)](#tools-on-a-mac-client-cant-reach-the-host-localhost-forwarder)
- [Reverse expose: publish a client's port through the host](#reverse-expose-publish-a-clients-port-through-the-host)
- [Remote access (Tailscale)](#remote-access-tailscale)
- [Local models — operating notes](#local-models--operating-notes)
- [Platform support](#platform-support)
- [Device keys](#device-keys)
- [Keyed LAN peers](#keyed-lan-peers)
- [Privacy](#privacy)
- [Command reference](#command-reference)
- [FAQ](#faq)
- [Contributing](#contributing)
- [Acknowledgments](#acknowledgments)
- [Development](#development)
- [License](#license)
- [Deep dives](docs/deep-dives.md) — client-wiring scopes, route forensics, plugin-cache archaeology, measured known issues

## Is this for you?

- 🧑‍💻 **You have more than one machine.** A beefy Apple Silicon Mac plus laptops that should borrow its GPU and its keys instead of each hoarding their own.
- 🏠 **You run a home lab.** One box becomes the inference appliance; everything else is a thin client.
- 👥 **A small team wants to share one set of API keys.** Centralize billing and secrets on a host; clients never see a key.
- 🤖 **You do agentic coding and want cheap + smart on tap.** Serve a big **orchestrator** model and a pool of cheap **workers** on the same endpoint, and let your agent fan out across both.
- 🔒 **Mac/Linux host, LAN-only, your hardware.** Client↔host traffic is plain HTTP on your private network behind a ferry key (the master key or a per-device key); cloud calls go host→provider over HTTPS with the host's keys. This is not a public gateway or a hosted service — and that's the point.

## Why not just…?

`llm-ferry` is built **on** LiteLLM and MLX — it's the glue that turns them into a shared LAN appliance. Honest comparison of **focus**, not "better":

| Capability | Per-device API keys | [Ollama](https://ollama.com) / [LM Studio](https://lmstudio.ai) | Raw [LiteLLM](https://github.com/BerriAI/litellm) proxy | [OpenRouter](https://openrouter.ai) (hosted) | **llm-ferry** |
|---|:---:|:---:|:---:|:---:|:---:|
| Keys stay on **your** hardware | ✗ *(on every device)* | n/a | ✓ | ✗ *(3rd party sees traffic)* | ✓ |
| Local GPU model serving | — | ✓ *(GGUF)* | — | — | ✓ *(MLX)* |
| Cloud provider proxy | ✓ *(each device)* | — | ✓ | ✓ | ✓ |
| Local **and** cloud on **one** endpoint | — | — | — | — | ✓ |
| One-command LAN client onboarding | — | — | — | — | ✓ |
| Named lanes + strict fallback hops | — | — | ✓ *(hand-config)* | partial | ✓ *(+ bundled skills)* |
| Multi-key worker pool, least-used + auto-cooldown | — | — | ✓ *(hand-config)* | n/a | ✓ *(template)* |
| Ferry models/files across LAN + forward proxy | — | — | — | — | ✓ |
| Cost | — | free | free | paid markup | free · OSS |

Ollama and LM Studio are excellent local runtimes; a raw LiteLLM proxy is a great cloud gateway; OpenRouter is a fine hosted aggregator. `llm-ferry` is for the specific job none of them targets: **sharing one Mac's local + cloud models across a LAN**, with the client onboarding, routing, and file/model ferrying that job needs — preconfigured.

## Features

- 🧾 **Run on your ChatGPT plan, not just API keys**: ChatGPT-subscription lanes log in once over OAuth, and lanes can carry metered fallback hops so an exhausted plan degrades to pay-per-token instead of erroring the client. The example Claude lanes use an OpenRouter API key.
- 🐙 **GitHub Copilot plan as a provider**: `ferry auth-copilot login` (or `import`, to reuse the sign-in VS Code or JetBrains already saved) lets lanes use `github_copilot/<model>`: GPT and Claude models from a Copilot subscription, over both OpenAI chat and Anthropic `/v1/messages`, so Claude Code can run on Copilot through ferry. Ferry keeps the short-lived Copilot token fresh and never starts a sign-in inside the server. [[Guide →]](docs/copilot-provider.md)
- 🌐 **One endpoint, every device** — OpenAI-compatible (`/v1/chat/completions`, `/v1/models`); Anthropic `/v1/messages` too, so **Claude Code runs on the ferry backend** (`claude-ferry` wrappers). [[The stack →]](#the-stack--eight-lanes-on-one-endpoint)
- 🧩 **Cline (VS Code) wired too** — `ferry cline` (or a plain bootstrap) points the Cline extension at the ferry endpoint by lane name, writing its file-backed provider config with snapshots first. [[Release →]](docs/releases/v1.40.0.md)
- 🤖 **Codex CLI and Prime Agent wired too** — `ferry codex` installs `codex-ferry` (heavy) / `codex-ferry-flash` wrappers (Codex's `/goal` works through them); `ferry prime` adds a `ferry` provider to Prime Agent's `models.json`. [[Release →]](docs/releases/v1.41.0.md)
- 🛠️ **Every popular agentic coding CLI wired too**: `ferry <client>` for Pi, oh-my-pi, Gemini CLI, Qwen Code, OpenHands, Open Interpreter, Goose, Aider, Codewhale, Reasonix, Crush, Kilo Code, Kimi Code and GitHub Copilot CLI: a `<client>-ferry` wrapper on your lanes, your own config left alone, `--unwire` to undo. The bootstrap wires the ones already installed. [[→]](#agentic-coding-clis)
- 🔑 **Keys stay on the host** — provider keys never leave the host; each client holds one ferry key — its own revocable [device key](#device-keys), or the shared master key on older setups. [[Privacy →]](#privacy)
- ⚡ **Local GPU + cloud, same endpoint** — Apple MLX inference on the Mac, or a cloud proxy, or both in one route config. [[Local GPU lanes →]](#the-local-gpu-lanes)
- 🧠 **Named lanes with explicit fallback hops** — clients pick a role (`heavy`, `flash`, …); you swap the backends without editing a single client. [[The stack →]](#the-stack--eight-lanes-on-one-endpoint)
- 🗺️ **Fleets** — switch every cloud lane between routing sets (e.g. `domestic` ↔ `international`), mid-session, no restart. Clients are locked to `domestic`; only the host may use the others. [[Fleets →]](#fleets)
- 🎛️ **Multi-key worker pool** — pooled deployments with least-used spread and automatic 429 cooldown/failover.
- 🚀 **One-curl client onboarding** — installs the CLI, writes the client profile, and auto-wires the editor (opencode / Claude Code / Cline in VS Code / Codex CLI / Prime Agent). [[Quickstart →]](#quickstart)
- 🎨 **Signal Studio route editor** — search your model library *and* the live public OpenRouter catalog, add/reorder/copy fallback hops, undo, preview the exact YAML diff, apply. Desktop, tablet, and phone layouts. [[Tour →]](docs/signal-studio.md)
- 📊 **See each request clearly** — first-text latency, duration, and reported tokens in the live dashboard; optional Grafana + VictoriaMetrics + VictoriaLogs for persistent observability. [[Dashboards →]](#dashboards--observability)
- 📦 **Ferry models & files across the LAN** — stream whole models from the host's HuggingFace cache, offer/fetch arbitrary files, or push over netcat. [[→]](#ferrying-models--files-across-the-lan)
- 🕳️ **Forward proxy for offline clients** — route a client's uv/PyPI/HuggingFace/git downloads through the host's connection. [[→]](#route-a-clients-downloads-through-the-host)
- 🔄 **Reverse tunnel for locked-down clients** — publish one of a client's own ports through the host, with the client only ever dialling out (`ferry relay` / `ferry expose`); browser VNC included, so a phone needs only a URL. [[→]](#reverse-expose-publish-a-clients-port-through-the-host)
- 🔐 **Encrypted drop for machines off the LAN** — `ferry drop` writes an authenticated, self-contained blob movable over any channel; `ferry pickup` verifies and decrypts it. The passphrase, not the carrier, is the security boundary. [[→]](#encrypted-transfer-off-the-lan--ferry-drop--ferry-pickup)
- 🪶 **Single-file CLI** — `zsh` + `python3` standard library only; clients fetch the CLI as one script over the LAN.

## Quickstart

**1 · Host (your Mac).** One line installs `uv`, MLX inference (`mlx-vlm`), the cloud proxy (`litellm`), and links the `ferry` CLI globally. The local GPU lanes are **opt-in**: the ~16 GB local model is downloaded only with `--with-local` (or `FERRY_LOCAL=1`):

```bash
curl -fsSL https://github.com/sblattj/llm-ferry/archive/refs/heads/main.tar.gz | tar xz && ./llm-ferry-main/host-bootstrap.sh
# or: git clone https://github.com/sblattj/llm-ferry.git && cd llm-ferry && ./host-bootstrap.sh
```

For cloud mode, set a provider key (never commit it) and start serving:

```bash
export OPENROUTER_API_KEY="..."      # or drop it in ~/.config/ferry/secrets.env
ferry auth-copilot login             # optional: GitHub Copilot subscription lanes (device code)
ferry up                             # serve the cloud lanes (local GPU lanes stay off); `ferry up -i` = pick from the live model catalog
ferry share                          # print the one-liner clients run (LAN share server on 8095)
```

**2 · Client (any other laptop on the same LAN).** Run the command `ferry share` prints — it embeds your host's live mDNS name and share port:

```bash
curl -fsSL http://your-mac.local:8095/client-bootstrap.sh | zsh
```

The bootstrapper is non-interactive when the host is reachable: it installs the `ferry` CLI to `~/.local/bin`, writes `~/.config/ferry/client.json`, wires opencode to the host endpoint, and adds `opencode-cloud` / `opencode-local` / `opencode-super` shell shortcuts — and, when `claude` is installed, `claude-ferry` / `claude-ferry-local` / `claude-ferry-super`. Cline in VS Code is auto-wired the same way (`ferry cline`'s takeover; skip with `--no-cline`, and close VS Code for the run). The Codex CLI gets `codex-ferry` / `codex-ferry-flash` wrappers in `~/.zshrc` (`--no-codex` skips; installed even before Codex is — `npm i -g @openai/codex`), and Prime Agent gets a `ferry` provider in its `models.json` (`--no-prime` skips; installed even before prime-agent is). Every [agentic coding CLI](#agentic-coding-clis) ferry knows (`ferry agents`) that is already installed gets its `<client>-ferry` wrapper too (`--no-<client>` skips one, `--no-agents` all, `--with-<client>` wires one before it is installed). Bare `opencode`, `claude` and `codex` are deliberately untouched. Then check in:

```bash
ferry status                     # connection health + the lanes the host serves
ferry msg "note"                 # send a quick note to the host's log
some-command 2>&1 | ferry log    # stream logs/errors back to the host
```

That's it — every editor and CLI on the client now talks to one endpoint on the host. Narrower takeover scopes, catch-ups, and full removal (`client-reset.sh` / `client-cleanup.sh`): [Deep dives](docs/deep-dives.md#opencode-takeover-scopes); the host reads client telemetry back with `ferry inbox` ([attribution internals](docs/deep-dives.md#reading-what-the-clients-sent)). If `ferry msg` or `ferry log` can't reach the host's share server, it says so and exits 1; run `ferry share` on the host.

> If ferry replaced your key-sync ritual, [⭐ star the repo](https://github.com/sblattj/llm-ferry). It helps other people find it.

## Agentic coding CLIs

`ferry <client>` points one more coding CLI at the ferry endpoint (`http://HOST:8090/v1`) with this client's device key (or the master key) and the `X-Ferry-Client` / `X-Ferry-Fleet` headers, on the `heavy` lane unless you pass `--model <lane>`. Each one installs a `<client>-ferry` wrapper in `~/.local/bin` and leaves the plain command, your config and your logins alone, so you choose per run.

```bash
ferry agents               # every client ferry knows, and which are installed here
ferry gemini               # wire one (same flags for all: --host --port --key --model)
gemini-ferry -p "hello"    # run it on ferry; plain `gemini` is unchanged
ferry gemini --unwire      # undo exactly what ferry wrote (--dry-run to preview)
```

- **The key stays out of argv and out of your config.** It lives in `~/.config/ferry/agents.key` (0600) and each wrapper reads it at run time.
- **What was written is recorded.** `~/.config/ferry/<client>.json` lists every file ferry created (with its hash) and every key it added to a file of yours. `--unwire` removes only those, keeps a file you changed since, and sets `<client>_mode` to `none` in `client.json`.
- **Bootstrap, reset and cleanup drive the same list.** The bootstrap wires each client that is already installed (`--with-<client>` wires one that is not yet, `--no-<client>` / `--no-agents` skip). `client-reset.sh` re-applies the ones whose mode is `full`, and `client-cleanup.sh` unwires them all.

| Client | Command → wrapper | What ferry writes | Limitation |
|---|---|---|---|
| [Pi](https://github.com/earendil-works/pi) | `ferry pi` → `pi-ferry` | One `ferry` provider inserted into `~/.pi/agent/models.json` (text-surgical, comments kept) | Edits your `models.json`; refuses `/* */` comments |
| [oh-my-pi](https://github.com/can1357/oh-my-pi) | `ferry omp` → `omp-ferry` | A ferry-owned extension `~/.config/ferry/omp/ferry-provider.ts` loaded with `-e` | The provider exists under `omp-ferry` only |
| [Gemini CLI](https://github.com/google-gemini/gemini-cli) | `ferry gemini` → `gemini-ferry` | `~/.config/ferry/gemini-settings.json` (system settings, API-key auth) | Gemini-native API only (`/v1beta`; device keys need a v1.52.0 host); the CLI rewrites the lane aliases `auto`, `pro`, `flash`, `flash-lite` |
| [Qwen Code](https://github.com/QwenLM/qwen-code) | `ferry qwen` → `qwen-ferry` | `~/.config/ferry/qwen-settings.json` via `QWEN_CODE_SYSTEM_SETTINGS_PATH` | none known |
| [OpenHands CLI](https://github.com/OpenHands/OpenHands-CLI) | `ferry openhands` → `openhands-ferry` | `~/.config/ferry/openhands/` as `OPENHANDS_PERSISTENCE_DIR` | Own history, MCP list and settings, apart from plain `openhands` |
| [Open Interpreter](https://github.com/openinterpreter/openinterpreter) | `ferry interpreter` → `interpreter-ferry` | Nothing but the wrapper (`-c` overrides) | The Rust `interpreter` (0.0.x); the legacy Python 0.4 one is not wired |
| [Goose](https://github.com/aaif-goose/goose) | `ferry goose` → `goose-ferry` | Nothing but the wrapper (env only) | Pick another lane with `FERRY_MODEL=<lane>` |
| [Aider](https://github.com/Aider-AI/aider) | `ferry aider` → `aider-ferry` | `~/.config/ferry/aider/model-settings.yml`, `model-metadata.json` | An `openai-api-key` in a `.env` or `.aider.conf.yml` beats the wrapper's key |
| [Codewhale](https://github.com/Hmbown/Codewhale) | `ferry codewhale` → `codewhale-ferry` | `~/.config/ferry/codewhale/config.toml` via `CODEWHALE_CONFIG_PATH` | Your own `~/.codewhale/config.toml` settings do not apply under the wrapper |
| [Reasonix](https://github.com/esengine/DeepSeek-Reasonix) | `ferry reasonix` → `reasonix-ferry` | A ferry-owned `REASONIX_HOME` (`config.toml`, 0600 `.env`) | Own sessions, skills and hooks; upstream unmaintained since 2026-11-12 |
| [Crush](https://github.com/charmbracelet/crush) | `ferry crush` → `crush-ferry` | `~/.config/ferry/crush/crush.json` via `CRUSH_GLOBAL_DATA` | A project `.crush.json` that sets `models.*` overrides the lane |
| [Kilo Code](https://github.com/Kilo-Org/kilocode) | `ferry kilo` → `kilo-ferry` | `~/.config/ferry/kilo/kilo.json` via `KILO_CONFIG` (`--global` also adds a `ferry` provider to `~/.config/kilo/kilo.json`) | The fleet header is fixed at wire time |
| [Kimi Code CLI](https://www.npmjs.com/package/@moonshot-ai/kimi-code) | `ferry kimi` → `kimi-ferry` | A ferry-owned `KIMI_CODE_HOME` | Starts with an empty profile; the archived Python `kimi-cli` is not wired |
| [GitHub Copilot CLI](https://github.com/github/copilot-cli) | `ferry copilot` → `copilot-ferry` | Nothing but the wrapper (BYOK env, no GitHub login needed) | none known |

Cline CLI shares `~/.cline` with the VS Code extension, so the existing `ferry cline` covers it (it now honors `CLINE_DIR` and `CLINE_DATA_DIR` the way the CLI does). Every client above was run through its wrapper against a stub endpoint in a throwaway `$HOME` (`lib/ferry-<client>.test.py`); the stub saw `POST /v1/chat/completions` (Gemini: `/v1beta/models/<lane>:streamGenerateContent`) with the key and `X-Ferry-Client`. How each client reads its provider config, with source citations: [Deep dives](docs/deep-dives.md#agentic-coding-cli-wiring).

## Recent releases

- **[v1.64.0: the install is about half the size](docs/releases/v1.64.0.md)**: `ferry install` leaves out six packages ferry never loads (224 MB instead of 435 MB), and `FERRY_WORKERS=2` is documented for hosts with little memory.
- **[v1.63.0: the Claude plan login is gone, Claude lanes go to OpenRouter](docs/releases/v1.63.0.md)**: `ferry auth-claude` is removed because Anthropic keeps that sign-in for Claude Code and its own apps; `claude-opus`, `claude-sonnet` and `claude-haiku` in the example route go to OpenRouter.
- **[v1.62.1: ferry rebuilt from its sources](docs/releases/v1.62.1.md)**: the generated `ferry` in v1.62.0 missed one comment change; rebuilt, no behavior change.
- **[v1.62.0: one local model loaded at a time, and hyphenated lane names](docs/releases/v1.62.0.md)**: the memory guard keeps at most one local model loaded whatever the budget (another request unloads the idle one, or gets a 503 while it is busy), and `LOCAL_ORCH_NAME` may hold hyphens, so the built-in model can answer as `local-inkling-mini`.
- **[v1.61.0: several local models side by side, under one memory guard](docs/releases/v1.61.0.md)**: `LOCAL_EXTRA_MODELS` adds local models next to Inkling, each on its own `local-<name>` lane, and a shared memory guard unloads idle ones (or answers 503) so two never load past the RAM budget; `ferry local-models` lists and wires them.
- **[v1.60.0: snapshot cache settings for the local model](docs/releases/v1.60.0.md)**: `LOCAL_ORCH_CHECKPOINT_ENTRIES`, `LOCAL_ORCH_CHECKPOINT_INTERVAL` and `LOCAL_ORCH_APC_MEMORY_GB` size the local model's snapshot cache, `LOCAL_ORCH_PEER_WINDOW` keeps LAN peers' window apart from the server's, and `ferry reload-local` restarts only the local model. Two chats taking turns went from 7 of 11 full rereads to none.
- **[v1.59.1: servers listen at once, and the tests run on every push](docs/releases/v1.59.1.md)**: ferry's HTTP servers stop waiting on a reverse DNS lookup that took 70 s on some Macs before they listened, the test suite runs green from a fresh checkout, and GitHub Actions runs it on every push and pull request (#20).
- **[v1.59.0: serve-proxy listens where you tell it](docs/releases/v1.59.0.md)**: `ferry serve-proxy --bind ADDR` picks the proxy's listen address, so it can serve loopback or one network only; the default stays every network (#19).
- **[v1.58.0: keyed LAN peers for the local model, and a window info route](docs/releases/v1.58.0.md)**: `ferry lan on --allow CIDR` lets LAN devices use the host's local model with a device key, inside an address allow-list, with a shared in-flight cap; `GET /v1/ferry/info` reports the local model's window (#16).
- **[v1.57.0: a localhost forwarder gets past macOS Local Network privacy](docs/releases/v1.57.0.md)**: `ferry forwarder install` relays `127.0.0.1` to the host through a launchd job run by Apple's own `perl`, so opencode and Claude Code reach the host when macOS blocks them from the LAN; bootstrap offers it, `ferry opencode` and `ferry claude` use it when it is up, and `ferry status` says when Local Network privacy is the problem (#14).
- **[v1.56.4: ferry install links the real file, and the wrappers hold no name or key](docs/releases/v1.56.4.md)**: `ferry install` links `~/.local/bin/ferry` to the file you ran (#12); `claude-ferry` and `codex-ferry` look up the client name and key when they run, so `~/.zshrc` holds neither (#13). Clients rerun the setup to get the new wrappers.
- **[v1.56.3: damaged markers in ~/.zshrc never cost you a line](docs/releases/v1.56.3.md)**: with a ferry marker missing, doubled or out of order, ferry leaves `~/.zshrc` as it is and says what to fix; replacing or removing a block keeps a backup (#11).
- **[v1.56.2: a client update keeps your OpenCode agents, and the goal plugin installs on OpenCode 2](docs/releases/v1.56.2.md)**: `ferry opencode` and `ferry update --client` update only ferry's own agent entries and keep your agents and permission rules (#9); the goal plugin installs on OpenCode 1.x and 2.x (#10).
- **[v1.56.1: the local lane's idle and start bounds work from secrets.env](docs/releases/v1.56.1.md)**: `FERRY_LOCAL_IDLE_SECS` and `FERRY_LOCAL_START_TIMEOUT` set in `~/.config/ferry/secrets.env` now take effect; v1.56.0 read them only from the shell.
- **[v1.56.0: the local model loads on demand and unloads when idle](docs/releases/v1.56.0.md)**: `ferry up` starts a small supervisor on `:8092` instead of the ~18 GB Inkling server; the first `local-orch` or `local-sub` request loads it, it stops after `FERRY_LOCAL_IDLE_SECS` (300 s) idle, concurrent first requests share one start, and a failed start is a clear 503 with no cloud fallback.
- **[v1.55.0: Inkling 2 Mini is the only local model](docs/releases/v1.55.0.md)**: `local-orch` and `local-sub` share one Inkling 2 Mini server with a DSpark drafter (about 56 tok/s, ~16 GB of weights); the Qwen, Nemotron and local Schematron lanes are retired and `schematron` runs off-box. `host-reset.sh` migrates your route config.
- **[v1.54.0: expose-tmux reconnects after a dropped tunnel](docs/releases/v1.54.0.md)**: after a Wi-Fi change, sleep or relay restart the tunnel comes back by itself (backoff 2 s doubling to 60 s); `--no-reconnect` keeps the old behavior.
- **[v1.53.1: the relay token stays off the command line](docs/releases/v1.53.1.md)**: `ferry expose --token -` asks for the relay token with no echo, `--token-file` reads it from a file, and the token never reaches a child's argv.
- **[v1.53.0: a phone reaches a laptop's tmux over ZeroTier](docs/releases/v1.53.0.md)**: `ferry tmux-key` trusts a phone's Blink key on a laptop, `ferry advertise` picks the address phones get, `ferry status` prints the paste-ready Blink line, and `ferry relay --bind` takes a list.
- **[v1.52.0: every agentic coding CLI](docs/releases/v1.52.0.md)**: `ferry <client>` for 14 more coding CLIs (Pi, Gemini CLI, Aider, Goose, Crush, Copilot CLI, ...), each proven end to end against the real binary; `ferry agents` lists them; bootstrap, reset and cleanup drive the same registry.
- **[v1.39.0 — per-device keys](docs/releases/v1.39.0.md)** — every client gets its own revocable key at bootstrap, with optional lane, requests-per-minute and monthly token limits; `ferry keys` manages them and the dash shows who spent what.
- **[v1.38.0 — safe help, clean pipes, named offers](docs/releases/v1.38.0.md)** — `--help` never runs a subcommand, colour only on a terminal, `ferry offer --as NAME` with `.app` signatures intact, and releases cut automatically on tag push.
- **[v1.37.0 — Claude subscription lanes](docs/releases/v1.37.0.md)**: a Claude Pro/Max login, removed in v1.63.0. [Full history →](docs/releases)

## The stack — eight lanes on one endpoint

`ferry up -c/-m` serves **one** model. Plain **`ferry up`** serves the **cloud lanes** of the stack. **`ferry up --with-local`** (or `FERRY_LOCAL=1` in the shell or `~/.config/ferry/secrets.env`, which makes a plain `ferry up` do the same) serves the full **stack**: eight named **lanes** on a single OpenAI-compatible endpoint, driven by a [LiteLLM config](https://docs.litellm.ai/docs/proxy/configs) plus one local MLX server. **The two local GPU lanes (one ~16 GB model) never start or download unless you opt in**, and once opted in the model loads only when a request needs it and unloads when idle (see [On demand](#on-demand-local-lanes)).

| Lane | Where it runs | What it is |
|---|---|---|
| **`heavy`** | cloud | The driving model; the domestic template has one fallback on the same ChatGPT subscription |
| **`medium`** | cloud | General work when advertised; the domestic template runs GPT-5.6 Terra at xhigh with an OpenRouter Terra fallback |
| **`flash`** | cloud | Explore worker; the domestic template runs GPT-5.6 Luna at xhigh, then Gemini Flash Latest, then Terra |
| **`super-flash`** | cloud | Compaction, title, and summary; `openrouter/~google/gemini-flash-latest` at minimal reasoning with throughput routing and no fallback |
| **`schematron`** | cloud | HTML→JSON structured extraction at temperature 0 (`openrouter/inference-net/schematron-v2-turbo`); no fallback; used by cdp-toolkit `extract_page`. It ran on the host GPU in v1.36.0 to v1.54.0; v1.55.0 moved it off-box so Inkling is the only local model |
| **`schematron-cloud`** | cloud | The same model as `schematron`, kept as its own lane for clients that bind to this name. Nothing falls back to it, deliberately |
| **`local-orch`** | host GPU | The smart local model (Inkling-2-Mini MLX 4-bit + DSpark speculative draft, on the one server shared with `local-sub`) |
| **`local-sub`** | host GPU | The local fan-out model: the same Inkling-2-Mini server as `local-orch` (one process on :8092) |

A lane **name is the contract** — the model behind it is swappable on the host without editing a single client, which is why lanes are named for their *role*, not a model id: clients just send `{"model":"local-sub",…}` to the endpoint like any OpenAI model.

**How it fits together.** LiteLLM on `:8090` is the only door. The two GPU lanes are served by one `mlx_vlm.server` process (Inkling-2-Mini on :8092 for both `local-orch` and `local-sub`) on an internal loopback port that LiteLLM fronts as ordinary OpenAI-compatible backends: a local and a cloud model are indistinguishable to a client apart from the name it asks for. The extraction lane can also run **beside** the stack on its own door (`:8094`) with `ferry up --schematron`, so a scraper workload never disturbs the main endpoint; that door needs no GPU. The first run seeds `~/.config/ferry/litellm.yaml` from [`litellm-route-example.yaml`](litellm-route-example.yaml) and **stops** for you to edit it (the `domestic.heavy`/`domestic.medium` primaries log in through the ChatGPT device-code session (no API key); the OpenRouter routes want `OPENROUTER_API_KEY`), then re-run.

Routing rules the template ships with (each with full forensic detail in [Deep dives](docs/deep-dives.md#route-config-forensics)):

- **Every cloud lane has a fallback entry**; the local lanes are deliberately outside every chain — a stopped GPU lane surfaces as an error rather than quietly spending a cloud quota.
- **Worker pools load-balance**: deployments sharing a `model_name` form a pool — least-used spread, automatic 429 cooldown — and OpenRouter deployments route to the fastest provider (`provider.sort: throughput`), re-ranked on OpenRouter's side every request.
- **Only lanes are advertised**: `/v1/models` lists lanes marked `model_info: {public: true}` and never a fallback hop, via a small ASGI filter — not a second process.
- **⚠ An alias has no fallback chain** — litellm resolves fallbacks by the raw model string, *before* alias resolution. Duplicate the deployment instead of aliasing it.
- ChatGPT-bridge lanes carry **ferry's neutral preamble** instead of litellm's injected Codex prompt — [what replaces it and how to verify](docs/deep-dives.md#claude-code-wiring--the-chatgpt-bridge).
- LiteLLM only **routes and fails over** — the agent logic lives in your client, and the bundled skills ([`add-fallback-orchestrator`](.claude/skills/add-fallback-orchestrator/SKILL.md), [`add-worker-model`](.claude/skills/add-worker-model/SKILL.md)) walk Claude Code through editing your `litellm.yaml` correctly.

**opencode auto-wiring.** `ferry opencode` takes opencode's config over so **every** agent routes through the host (`--local` picks the GPU pair). Two keys are replaced outright: `model` → `ferry/<driver>` and `small_model` → the inexpensive lane. In `agent`, ferry updates only its own entries: the `ferry/...` pins on the agents in the map below, plus the descriptions of `light` and `standard`. Your own agents, an agent you moved to another provider, and any other key you or another tool added (a `permission` block, a prompt) stay as they are. The top-level `permission` is set to `"allow"` only when the config has none. If the host's lane list can't be read, a `standard` agent that already has a model is left alone. Everything else (`mcp`, `lsp`, `theme`, your own keys) is left exactly as it was, and the previous config is snapshotted before every write. Agents dropped by v1.56.1 or earlier are in those snapshots (`opencode.<time>.jsonc`, next to the config, newest 10 kept by default). Agent → lane map:

| role | agents | cloud | GPU |
|---|---|---|---|
| driver | `build`, `plan` | `heavy` | `local-orch` |
| light (0-50) | `light` | `flash` | `local-sub` |
| standard (51-100) | `standard` | `medium` when advertised; otherwise `flash` | `local-sub` |
| explore | `explore` | `flash` | `local-sub` |
| compaction / title / summary | `compaction`, `title`, `summary` | `super-flash` | `local-sub` |

The goal plugin the takeover installs is [`opencode-goal-pro-max-complete-plugin`](https://github.com/sblattj/opencode-goal-pro-max-complete-plugin) v1.5.3. It was renamed from `sblattj/OpenCode-goal-plugin`, and that repo is gone. Old spellings are migrated. It works with OpenCode 1.x and 2.x: ferry asks `opencode --version` and uses the plugin spec and install command that version takes. If your config already loads the plugin from a local path or `file://` URL (for example from the plugin's own installer), ferry writes no remote spec, removes any that is there, and skips the pre-install. It has its own forensic history — [install internals](docs/deep-dives.md#the-opencode-goal-plugin-install-internals).
## Fleets

A **fleet** is a complete routing set — a primary and a fallback entry for every cloud lane (`heavy`, `medium`, `flash`, `super-flash`) — living in the same `litellm.yaml`, distinguished only by a `<fleet>.<lane>` prefix on deployment names. Clients keep sending bare lane names exactly as before; the front door resolves each request from an explicit `X-Ferry-Fleet` header, the caller's own sticky selection, or the host-wide default. The host can move between fleets without a config edit or a restart. A client cannot: see the lock below.

| Template fleet | `heavy` | `medium` | `flash` | `super-flash` |
|---|---|---|---|---|
| `domestic` | GPT-6 Astra → GPT-5.6 Sol, both on the ChatGPT subscription at `xhigh` | GPT-5.6 Terra on the ChatGPT subscription (`xhigh`) → GPT-5.6 Terra on OpenRouter (`xhigh`); used by standard when advertised | OpenRouter GPT-5.6 Luna (`xhigh`) → Gemini Flash Latest (`xhigh`) → GPT-5.6 Terra (`xhigh`); used by light and explore | `openrouter/~google/gemini-flash-latest` (`minimal`, throughput); deliberate empty fallback list; used by compaction/title/summary |

Generic tier names also work as bare model names: `light` is an alias for `flash` and `super-light` for `super-flash` (as `orch`/`orchestrator` are for `heavy`), resolved through the same fleet rules and limited/metered as their target lane. They are not listed in `/v1/models`.

```bash
ferry fleet ls                    # list fleets, primaries, the default, and `keys missing` if unset
ferry fleet show                  # who am I, my resolved fleet, every client's selection
ferry fleet use international     # host only: the host follows `international` from now on
FERRY_FLEET=international opencode-super   # host only: one-shot pin, regardless of sticky selection
```

**Only the host may use a non-domestic fleet. Every client is locked to `domestic`.** A client's bare lanes always resolve to `domestic`, even if the host-wide default is `international`. A client that asks for anything else gets HTTP 403 — an `international.*` model name, an `X-Ferry-Fleet: international` header, or `ferry fleet use international` (`POST /v1/ferry/fleet`). The message is `this ferry host locks clients to the domestic fleet; 'international' is host-only`. On a client, `ferry fleet use international` prints that message plus `Clients are locked to the domestic fleet on this host; ask the host operator.` and exits 1, and `ferry fleet ls` marks every non-domestic fleet `(host only)`. "Host" is strict: a request from loopback with no device key, no `X-Forwarded-For`, `Forwarded`, `X-Real-IP` or `Tailscale-*` header, and an `X-Ferry-Client` that is absent or `host`. A client reaching the host through `tailscale serve` is therefore a client.

**The `domestic` fleet is US-only, and ferry enforces it.** `ferry up` and `ferry reload` refuse to load a route config in which any `domestic.*` lane (or a fallback or `model_group_alias` target it reaches) points at a Chinese model or provider such as Kimi, GLM/z.ai, DeepSeek or Qwen. The error is `Error: the domestic fleet must use US models only; refusing to load <path>:`, followed by the offending lane, how it is reached, and the matching field. `ferry reload` checks before it stops anything, so the running proxy is left alone. Put such models in `international`. The front door runs the same check at startup and refuses to start on a violation. A litellm hook also checks every request against the deployment it actually landed on: it refuses any domestic-lane request, and any request from a client, that reaches a Chinese deployment. That covers a deployment swapped or added at runtime. `ferry status` on the host warns `WARNING: :8090 is served by <argv>, not ferry's front door — the domestic-fleet guard and client lock are NOT active. Run: ferry reload` when something other than ferry's front door (a bare `litellm --config ...`, say) holds the front-door port.

Fleet internals — sticky-selection vs `FERRY_FLEET` visibility, the strict host definition, international-fleet guidance — in [Deep dives](docs/deep-dives.md#fleets--configuration-detail).

## The local GPU lanes

The local GPU lanes are **opt-in**. Both lanes run under `mlx-vlm` (one server) and start together with `ferry up --with-local` (or a plain `ferry up` when `FERRY_LOCAL=1`); each can also be served alone on `:8090` with `ferry up --local-orch` / `--local-sub`. Fetch the weights with `ferry install --with-local`. `./host-reset.sh --full` relaunches them only if you opted in or they were already running.

### On-demand local lanes

The local model is not a service that stays up: it comes up for a request, does the work, then goes down. `ferry up --with-local` starts a small supervisor on `127.0.0.1:8092` (the address the route config points both lane names at), not the model. It holds no GPU memory while idle.

- The first `local-orch` or `local-sub` request starts `mlx_vlm.server` on the internal `127.0.0.1:8093`, waits for the weights to load (tens of seconds cold, bounded by `FERRY_LOCAL_START_TIMEOUT`, default 600 s), then serves it, streaming included. Requests that arrive during the load share the same start.
- With nothing in flight for `FERRY_LOCAL_IDLE_SECS` (default 300 s) the supervisor stops the server and its ~18 GB footprint is freed. A request still streaming keeps it up.
- A start that crashes or times out fails the request with a 503 that says so. Local lanes still have no cloud fallback.
- `GET /v1/models`, `/health` and `ferry status` never load the model. `ferry status` shows whether it is loaded; `curl -s http://127.0.0.1:8092/ferry/local` gives the supervisor's state as JSON.
- No orphans: the server runs under a guard tied to the supervisor by a pipe, so it dies with the supervisor even on `kill -9`, and the supervisor reaps a stale server left on `:8093` by an earlier run. `ferry down` stops both.
- Set either variable in the shell or `~/.config/ferry/secrets.env` before `ferry up`. `ferry up --local-orch` (the lane alone on `:8090`) is on demand the same way.

- **`local-orch` and `local-sub`: Inkling-2-Mini, MLX 4-bit** (`lmstudio-community/Inkling-2-Mini-MLX-4bit`, ~16 GB). One `mlx_vlm.server` on internal `127.0.0.1:8092` serves both lane names, so the driver and the fan-out workers share one resident copy of the weights. It runs with a **DSpark speculative drafter** (`~/.local/share/llm-ferry/drafters/Inkling-2-Mini-DSpark`, ~0.6 GB, built by `ferry install --with-local` from the MTP head of `thinkingmachines/Inkling-2-Mini` via `mlx_vlm.split_mtp`) passed with `--draft-block-size 5`: about 56 tok/s decode through `mlx_vlm.server`, peak memory about 22 GB. KV quantization is off by default on this lane, because draft verification crashes on a quantized KV cache. mlx-vlm is pinned to 0.8.1. Since v1.56.0 the server is loaded on demand (below); port 8093 is its internal port.
- **Retired in v1.55.0:** the Qwen3.8-27B nvfp4 (`local-orch`), Nemotron 3 Nano (`local-sub`, :8093) and Schematron-8B (`schematron`, :8100) local lanes. `./host-reset.sh` rewrites a route config that still points at them, with a backup, and `ferry down` still frees the retired ports.

### Several local models

Inkling stays the built-in model (`local-orch`, `local-sub`, and also `local-inkling`; set `LOCAL_ORCH_NAME` to rename that third lane, with lower-case letters and digits and single hyphens between words, so `LOCAL_ORCH_NAME=inkling-mini` gives `local-inkling-mini`). Further models run beside it, each with its own on-demand supervisor and lane `local-<name>`. Nothing changes until you list one: with `LOCAL_EXTRA_MODELS` empty (the default) the stack launches exactly as before.

- `LOCAL_EXTRA_MODELS="qwen"`: space-separated names, lower-case letters and digits (no hyphens: each name becomes part of the `LOCAL_<NAME>_*` variable names).
- Per name, with the name in upper case: `LOCAL_QWEN_MODEL` (HF id), `LOCAL_QWEN_PORT` (the supervisor, what the route config points at), `LOCAL_QWEN_BACKEND_PORT` (internal) and `LOCAL_QWEN_GB` (peak memory estimate) are required. 8102 and 8103 are free for the first extra model.
- Optional: `LOCAL_QWEN_BIN` (a directory holding the `mlx_vlm.server` this model needs, for a model that wants another mlx-vlm version; empty uses the one on `PATH`), and `_DRAFT`, `_DRAFT_BLOCK`, `_KV_BITS`, `_MAX_KV` (default `LOCAL_MAX_KV`), `_MAX_SEQS` (default `LOCAL_MAX_SEQS`), `_APC_BLOCKS`, `_CHECKPOINT_ENTRIES`, `_CHECKPOINT_INTERVAL`, `_APC_MEMORY_GB`, which mean what the `LOCAL_ORCH_*` settings mean.
- `LOCAL_ORCH_GB` (default 36) is Inkling's peak estimate. `LOCAL_RAM_BUDGET_GB` is the most memory one local model may take; empty means 60% of the machine's RAM.
- `ferry up` checks the whole list first and stops with an error for a bad name, a missing setting, a port that collides with another model or with one ferry uses, a `_BIN` with no `mlx_vlm.server`, or a model bigger than the budget on its own.

**The memory guard.** With extra models configured, every local supervisor shares one guard (entries under `~/.local/state/llm-ferry/local-guard`), and it keeps **one local model loaded at a time**, however large the budget. Before a model loads, its supervisor asks every other loaded model that is idle, oldest first, to unload. A model with a request in flight is never unloaded: the new request gets a 503 such as `memory guard: one local model at a time; qwen is busy`. A model whose estimate alone passes the budget never loads (503 `memory guard: ... more than the budget`). Probes never load a model, and a model still unloads after `FERRY_LOCAL_IDLE_SECS` idle as before.

**Seeing and wiring them.** `ferry local-models` lists each lane, its model, port, GB estimate and whether it is loaded (probes only), plus the budget. `ferry local-models --yaml` prints the route-config stanzas for the extra lanes and the `local-inkling` alias, to paste under `model_list:` in `~/.config/ferry/litellm.yaml`; it never edits that file. `litellm-route-example.yaml` carries a commented-out `local-qwen` stanza. `ferry reload-local` restarts the extra supervisors too, and `ferry down` frees their ports.

Example, a second model that needs a newer mlx-vlm in its own venv, in `~/.config/ferry/secrets.env`:

```bash
LOCAL_EXTRA_MODELS="qwen"
LOCAL_QWEN_MODEL="lmstudio-community/Qwen4-35B-A3B-MLX-4bit"
LOCAL_QWEN_PORT=8102
LOCAL_QWEN_BACKEND_PORT=8103
LOCAL_QWEN_GB=45
LOCAL_QWEN_BIN="$HOME/.venvs/mlx-vlm-next/bin"   # holds its own mlx_vlm.server
LOCAL_QWEN_MAX_KV=131072
```

Then `ferry local-models --yaml`, paste the stanzas, and `ferry down && ferry up --with-local`.

These are **defaults**: swap the model for an MLX-compatible one your Mac's unified memory can hold via `LOCAL_MODEL_ORCH` / `LOCAL_MODEL_SUB` in `lib/ferry-core.zsh` (then `./build.zsh`). While loaded, the Inkling server keeps ~16 GB of weights resident before any KV cache; the governor below keeps that safe, with per-lane overrides (`LOCAL_SUB_MAX_KV`, …) to shrink one lane without touching the others.

## Dashboards & observability

```bash
ferry dash --open              # live web dashboard at http://localhost:8091
FERRY_EVENTS=on ferry up       # arm the per-request event tap, then re-open dash
ferry dash --grafana --open    # full Grafana + VictoriaMetrics + VictoriaLogs stack
```

- **Signal Studio** puts the configured model library, editable fallback routes, and live traffic in one local workspace. Its library also searches the live [public OpenRouter catalog](https://openrouter.ai/docs/api/api-reference/models/list-all-models-and-their-properties) — model IDs, context length, pricing, capabilities. Drag or tap to add/reorder/copy hops, undo, keep the primary pinned until you explicitly promote another backend, then **Edit → Preview changes → Apply** with a snapshot saved before writing. Fleet tabs filter the routes in view; tablet and phone layouts included. [Open the Signal Studio guide →](docs/signal-studio.md)
- **Live traffic** (event tap on): every public lane drawn as its chain of hops — the served hop lit green, the hops it walked past lit red with the status code that pushed it on — plus per-deployment health and a feed of the last 200 requests with first-text latency, total duration, streaming mode, and reported input/output/reasoning tokens. The tap is **off by default**, forwards every request unmodified, and drops rather than ever blocking a response.
- **Schema repair, recorded**: the front patches tool schemas a provider is known to reject *without an error* (e.g. Gemini's `array_without_items`) and records what it found — forensics in [Deep dives](docs/deep-dives.md#event-tap-schema-repair--attribution).
- **Grafana stack** on localhost (`:3001`, login `admin` / `ferry-observ`): request-rate, error-rate, and latency dashboards, per-model usage (requests, tokens, spend), a **Failures & Fallbacks** view, and searchable proxy logs, persisting across sessions. All OSS, $0. See [`observ/README.md`](observ/README.md).

## Encrypted transfer off the LAN — `ferry drop` / `ferry pickup`

For machines that aren't on your network at all — a cloud desktop, a VDI, a locked-down work laptop that can only make outbound requests:

```bash
ferry drop brief.md                   # -> brief.md.ferrydrop + a fresh passphrase
ferry drop --msg "the API is at :8090"
# on the other machine, once the blob has arrived by any means at all:
ferry pickup brief.md.ferrydrop
```

Ferry supplies **confidentiality, not delivery** — a deliberate limit that keeps it free of any account, credential file, or third-party service. The blob is AES-256-CBC with PBKDF2 (600k iterations) plus an HMAC-SHA256 over header and ciphertext, verified *before* the decrypt path runs; a modified blob fails closed. **The passphrase is the entire security boundary**, so send it by a *different* channel than the blob. Needs only `openssl` (stock macOS LibreSSL and OpenSSL 3.x blobs are mutually decryptable). Full format and exit-code detail: [Deep dives](docs/deep-dives.md#encrypted-drop--crypto-detail).

## Ports

**8090** endpoint · **8091** dashboard · **8094** extraction door · **8095** LAN share · **8096** HF proxy · **8097** forward proxy · **8098** relay · **8099** VNC viewer · **8101** default tmux/ssh publish port · **8092** internal MLX backend · **9099** netcat; the full table with who starts each: [Deep dives](docs/deep-dives.md#ports).

## Ferrying models & files across the LAN

`ferry` moves whole models (from the host's local HuggingFace cache) and arbitrary files/dirs from the **host** to a **client**, over three transports:

```bash
ferry pull lmstudio-community/Inkling-2-Mini-MLX-4bit --host your-mac.local   # http: stream from the host's HF cache (8095)
ferry pull org/model --host your-mac.local --transport hf          # EXPERIMENTAL: through the host's HF proxy
ferry offer ~/datasets/eval.jsonl                                  # host: record files for clients (name = basename)
ferry offer --as evals ~/datasets/v2                               # host: choose the name clients ask for
ferry get eval.jsonl --host your-mac.local --to ./data             # client: fetch by name
ferry receive --port 9099 --to ./incoming                          # direct push: client listens (netcat)
ferry send ~/some/dir client-laptop.local --port 9099              # ...then the host pushes
curl -fsS http://your-mac.local:8095/manifest                      # plain curl too: cached models + offered files
```

`ferry serve-hf` (experimental) is a pass-through proxy to `https://huggingface.co` (port 8096, LFS→CDN redirects followed), so a client with `HF_ENDPOINT=http://<host>:8096` downloads *through* the host.

## Route a client's downloads through the host

A client with no (or limited) internet pulls its own dependencies and models *through* the host — **anything that honors the standard proxy env vars**, routed via the host's own connection, no caching:

```bash
ferry serve-proxy                            # host
eval "$(ferry env)"                          # client: HTTP(S)_PROXY / HF_ENDPOINT / NO_PROXY exports
uvx whosaid ...                              # uv/PyPI, huggingface_hub, git, curl — via the host
```

`ferry env` stays `eval`-able (`--write` persists into `~/.zshrc`, with a backup); HTTPS goes via `CONNECT` tunneling with backpressure, so a CDN pushing a multi-GB model cannot outrun a slower LAN client.

The proxy listens on every network (`0.0.0.0`) by default. `ferry serve-proxy --bind ADDR` limits it to one address: `--bind 127.0.0.1` keeps it on the host, and an interface IP (a ZeroTier or Tailscale address, say) serves only that network.

## Survive a reboot (host autostart)

The endpoint (`8090`), share server (`8095`) and relay (`8098`) are background processes, so a reboot drops them all. Three things bring them back:

- `ferry up` (every mode except `--schematron`) also starts the share server if it is down, and the relay too on hosts that have run `ferry relay` once (a host that never set one up gets no LAN listener on `8098`). It leaves running ones alone and warns if another process holds the port. `FERRY_SHARE_RELAY=0` skips this.
- `ferry update --host` (`host-reset.sh`) starts the relay when its port is free and the host has run `ferry relay` once (it never restarts a running relay, which would drop published clients), then installs the login autostart below, even if its final verify step reported problems. `FERRY_AUTOSTART=0` skips the install.
- The login autostart restores everything with no one at the keyboard. Install it once (or let `ferry update --host` do it):

```bash
ferry autostart install      # writes ~/Library/LaunchAgents/com.llm-ferry.host.plist and loads it
ferry autostart status       # installed? loaded? plus the last lines of the boot log
ferry autostart uninstall    # unload and remove it
```

At login the agent runs `ferry boot`, which waits (up to 60s) for the network, starts `ferry up` if nothing listens on `8090` (and checks `/health/liveliness` for up to 90s, so a boot that leaves the endpoint dead is reported as a failure; with no `~/.config/ferry/litellm.yaml` yet it asks you to run `ferry up` by hand once), then makes sure the share server (`8095`) is up, and the relay (`8098`) too if this host has run `ferry relay` once. It only starts what is missing, so re-running it is harmless; `install` is idempotent too. Output goes to `~/.config/ferry/boot.log`. Host and macOS only; a client refuses to install it, and `ferry boot` on a machine that has since become a client does nothing.

## Tools on a Mac client can't reach the host (localhost forwarder)

macOS Local Network privacy decides, per app, whether a program may talk to other machines on the LAN. A program with no app to answer for it can be denied without a prompt: a CLI started by launchd, or anything under a tmux server that launchd started. Then `opencode`, Claude Code, `bun` and `node` fail with `EHOSTUNREACH` or `FailedToOpenSocket` while `curl` (an Apple binary) still reaches the host, which makes the host look fine and the tool look broken. Loopback is not covered by the check.

The forwarder is a per-user LaunchAgent that runs Apple's `/usr/bin/perl` with a small TCP relay from `127.0.0.1:<port>` to the host in `~/.config/ferry/client.json`. No sudo, no root daemon.

```bash
ferry forwarder detect      # is Local Network privacy the problem? exit 3 = yes, 4 = host down
ferry forwarder install     # write ~/Library/LaunchAgents/com.llm-ferry.forwarder.plist, load it, check /v1/models through it
ferry update                # re-wire opencode and Claude Code; they now use 127.0.0.1
ferry forwarder status      # installed? loaded? relay? answering? plus the log tail
ferry forwarder uninstall   # stop and remove it, then run ferry update to point the tools back at the host
```

- `install` listens on `127.0.0.1:<the host's port>` by default (`--listen 127.0.0.1:PORT` picks another, and anything that is not loopback is refused), relays to client.json's host (`--target HOST:PORT` overrides), refuses a port something else already holds, and fails loudly if the host does not answer through it. `--dry-run` prints the plist and changes nothing. The relay resolves the host name on every connection and copies bytes unchanged, so streaming responses pass through. Its log is `~/.config/ferry/forwarder.log`.
- `ferry opencode` and `ferry claude` wire `127.0.0.1:<listen port>` whenever the forwarder relays to the same host and port they would use and answers right now. Otherwise they wire the host directly, as before. `--no-forwarder` always wires the host directly.
- `ferry status` on a client shows a `forwarder:` line, says whether Local Network privacy blocks this machine (it compares `curl` with a non-Apple runtime: `bun`, `node` or a non-Apple `python3`), and warns when opencode is wired to a loopback relay that no longer answers.
- The client bootstrap runs `ferry forwarder detect` and, on macOS with a block, asks whether to install it before the tools are wired (`--forwarder` installs it without asking, `--no-forwarder` never offers it; neither removes one that is installed, use `ferry forwarder uninstall` for that). On a rerun a forwarder that already relays to this host and answers is left alone; otherwise it is refreshed on its own listen address, so it follows a changed host. `client-cleanup.sh` and `client-to-host.sh` remove it.
- Known gap: only `ferry opencode` and `ferry claude` switch to the forwarder on their own. The other wired CLIs (Cline, Codex, Prime and the `ferry agents` list) still point at the host; give them `--host 127.0.0.1 --port <listen port>` by hand if they hit the same block.

## Reverse expose: publish a client's port through the host

Every other feature pushes **host → client**. This is the missing direction: a locked-down laptop that can only make **outbound** connections dials the host, and the host does the listening.

```bash
ferry relay                                  # host: accept registrations, publish ports
ferry expose 4290 --as 4290 --token -  # client: serve 127.0.0.1:4290 from the host (paste the token at the hidden prompt)

ferry expose-vnc --token -   # client: publish the screen (RFB preflight, kind: vnc)
ferry serve-vnc --fetch            # host, once: download the pinned noVNC release
ferry serve-vnc                    # host: browser VNC viewer + WebSocket bridge on 8099

ferry expose-tmux --token -  # client: publish an sshd (system one if Remote Login is on, else a no-sudo one; kind: tmux)
ferry tmux                         # host: ssh in through the relay and attach a tmux session
ferry tmux --dir '~/code/foo'      # same, but a NEW session starts in that client directory (~ = the client's home)
ferry tmux-key add ~/blink.pub     # client: also trust another key (a phone's Blink key); list / revoke undo it
```

For `expose-tmux`, ssh is what authenticates and encrypts. Remote Login is no longer required: with it off (or with `--user-sshd`) the client runs its own no-sudo sshd on `127.0.0.1`, pubkey-only, trusting just the host's ferry key (`~/.config/ferry/tmux_ed25519`, made by `ferry relay` and fetched over the relay), and stops it with the tunnel; `--system-sshd` forces the system sshd on port 22. The token authenticates the client that *registers* — expose something with its own auth. Keep it off the command line: `--token -` asks for it with no echo (or reads it from a pipe, e.g. `pbpaste | ferry expose-tmux --token -`), `--token-file PATH` reads a file, and either way it is saved to `~/.config/ferry/relay-token` (0600) after the first successful run, so later runs need no flag at all. `--token <value>` still works but warns, since it lands in shell history; ferry never passes the token to a child process's argv, where `ps` would show it. Ferry's own ports are refused as publish targets outright. Published ports bind every interface by default; `--bind` takes a comma list of IPv4s, `lan` or `zerotier` (`--bind lan,zerotier`, or `--bind 127.0.0.1` to keep exposures host-local), remembers it for the next `ferry relay`, and `--bind default` forgets it. `ferry status` lists them, `ferry down` tears the relay down. How the bytes move, teardown semantics, and the VNC security model: [Deep dives](docs/deep-dives.md#reverse-expose--how-the-bytes-move).

`expose-tmux` stays up on its own. When the tunnel drops (the laptop changes Wi-Fi network, sleeps, or the host's relay restarts), it dials the relay again, waiting 2 s, then 4 s, and doubling up to 60 s between tries; the user sshd keeps running across retries. It also waits for a relay that is not up yet, so a login agent can start it. It still exits on a bad token. `--no-reconnect` gives the old behavior: exit at the first drop. Plain `ferry expose` stays one-shot unless you pass `--reconnect`. To survive the process itself dying or a logout, run it under launchd with `KeepAlive`; the token file (`--token-file ~/.config/ferry/relay-token`) keeps the token out of the plist.

### Phone or tablet over ZeroTier (Blink)

An iPhone or iPad on the same [ZeroTier](https://www.zerotier.com) network as the host can open a client's tmux from anywhere, with no port forwarding. The phone dials the host's ZeroTier address, the relay splices it to the laptop that ran `expose-tmux`, and the laptop's sshd decides whether the phone's key gets in.

S-T: ZeroTier is a private network your devices join from anywhere, so the phone sees the host at a fixed `10.x` address even on cellular.

```bash
# host, once: hand phones the ZeroTier address (default: the LAN one)
ferry advertise zerotier

# client (the laptop): publish its sshd; first time only, paste the relay token at the hidden prompt
ferry expose-tmux --token -          # later runs: plain `ferry expose-tmux` (the token is saved)

# client (the laptop), once per phone key; no restart, it works on the next login
ferry tmux-key add 'ssh-ed25519 AAAA... blink@iphone'   # paste the key from Blink: Settings > Keys > (key) > Copy Public Key
ferry tmux-key list
ferry tmux-key revoke blink@iphone                       # by name, fingerprint or the key itself

# host: the line to paste into Blink, one per published laptop
ferry status
#   Blink/iOS (zerotier):  ssh -p 8101 alice@10.147.17.5
```

- **Use the IP, not `.local`.** Bonjour names do not cross ZeroTier on iOS, so `ferry status` prints the address itself. `ferry advertise` with no argument shows what it would print and both candidates; `FERRY_ADVERTISE=` or `ferry status --advertise lan|zerotier|<IPv4>` overrides it once. When ZeroTier is down, `zerotier` resolves to nothing rather than falling back to the LAN.
- **The relay must listen on that address.** The default (every interface) already does. If you narrowed it, use `ferry relay --bind lan,zerotier`; `ferry status` says when the advertised address is not one the relay binds.
- **Where the trust lives.** Keys are stored in `~/.config/ferry/tmux-keys` (0600) on the laptop and written into the no-sudo sshd's `authorized_keys` next to the host's ferry key, now and on every `expose-tmux` start, so they survive restarts. A laptop that publishes its system sshd (Remote Login) needs `ferry tmux-key add <key> --system`: that appends one line ending in `ferry-tmux-key:<name>` to `~/.ssh/authorized_keys`, and `revoke` removes only lines with that marker, never yours. Revoking does not close a session that is already open.
- **Mosh.** Mosh needs UDP straight to the machine it runs on, and the relay only carries TCP, so mosh to a laptop is not supported. Mosh to the host instead (`mosh alice@10.147.17.5` in Blink), then run `ferry tmux` there: the roaming and the flaky-network handling cover the phone's leg, and the host's leg to the laptop is the relay's ssh.

## Remote access (Tailscale)

The endpoint is a LAN appliance; ferry publishes nothing to the internet. When you want it from *outside* the LAN, front it with [Tailscale Serve](https://tailscale.com/kb/1242/tailscale-serve) — one command on the host puts a real TLS certificate and your tailnet's identity in front of the same local port:

```bash
# host: serve the endpoint over the tailnet
tailscale serve --bg --https=443 http://127.0.0.1:8090

# client: re-point client.json at "your-mac.<tailnet>.ts.net", then regenerate with the real key
ferry opencode --key <master-key>     # or: ferry claude --key <master-key>
```

**What this does not cover:** the share server (`8095` — bootstrap, `pull`/`get`, `/hq` telemetry), the relay (`8098`), and the download proxies stay LAN-only — a remote client can drive inference but cannot bootstrap, ferry files, or send telemetry. This is a documented recipe, not an integration: ferry does not install, start, or manage Tailscale for you.

## Local models — operating notes

**KV-cache memory governor:** local launches ship with `--kv-bits 4`, `--max-kv-size 131072`, `--max-num-seqs 4`, and `APC_NUM_BLOCKS=512`. Measured on a 128GB M5 Max during a 121k-token agentic session: peak GPU footprint dropped **97 GB → 56 GB**, idle retained memory fell **57 GB → 35 GB**, and decode ran **~60% faster**. Monitor live usage with `footprint <pid>` (`ps` RSS does not show Metal wired memory) — `ferry status` prints it per lane. Disable any knob by setting it to `""` in `lib/ferry-core.zsh`, or govern one lane only with the per-lane overrides (`LOCAL_ORCH_MAX_KV`, `LOCAL_SUB_MAX_SEQS`, …).

**Snapshot cache:** Inkling saves snapshots of whole chats, not prefix blocks, so `APC_NUM_BLOCKS` does not apply to it. mlx-vlm keeps 2 snapshots and saves up to 2 per request, so when two chats take turns each one pushes the other out and the next turn reads its whole chat again. Three settings, empty by default (mlx-vlm's own values), set them in `~/.config/ferry/secrets.env`:

| Setting | Server env | Meaning |
|---|---|---|
| `LOCAL_ORCH_CHECKPOINT_ENTRIES` | `APC_CHECKPOINT_ENTRIES` | snapshot slots (mlx-vlm: 2) |
| `LOCAL_ORCH_CHECKPOINT_INTERVAL` | `APC_CHECKPOINT_INTERVAL_TOKENS` | `0` turns the in-between snapshot off, so each request saves one |
| `LOCAL_ORCH_APC_MEMORY_GB` | `APC_MEMORY_MAX_GB` | snapshot memory limit (mlx-vlm: 8 GB) |
| `LOCAL_ORCH_PEER_WINDOW` | `FERRY_LOCAL_WINDOW` | the window `GET /v1/ferry/info` reports to LAN peers (default `LOCAL_ORCH_MAX_KV`) |

Measured on a 128GB M5 Max with two chats (40k and 25k tokens) taking 13 turns: the defaults read the whole chat again on 7 of 11 returns (about 300 s in all); `LOCAL_ORCH_MAX_KV=131072` with 8 slots, interval 0 and a 16 GB limit read none again (104 s), with about 7 GB more peak memory. With the interval at 0, 8 slots hold the last 8 turns across all chats, not 8 chats. The server summarizes a chat by itself at 3/4 of `LOCAL_ORCH_MAX_KV`, so the bigger window also moves that 1 to 2 minute stall from 49,152 to 98,304 tokens; `LOCAL_ORCH_PEER_WINDOW=65536` keeps LAN peers on their old chat limit. After a change, `ferry reload-local` restarts only the local server (it waits until nothing is in flight); the front door and the cloud lanes stay up.

Measured known issues (the `local-orch` deep-prefill streaming crash (self-recovering), the draft + quantized-KV crash (still true for the DSpark draft, so the Inkling lane runs with KV quantization off) and the config that avoids it, and empty `/compact` summaries on huge sessions) live in [Deep dives](docs/deep-dives.md#local-model-known-issues).

## Platform support

| Platform | Local MLX serving | Cloud proxy · route · dash · client wiring · LAN share/transfer |
|---|:---:|:---:|
| **macOS (Apple Silicon)** | ✓ | ✓ |
| **Linux / Ubuntu** | — *(macOS only)* | ✓ |

**Local GPU serving uses Apple MLX and is macOS / Apple Silicon only.** On Linux, `ferry up --with-local` automatically degrades to the cloud lanes (a plain `ferry up` is already cloud-only); serve models with `--route`, `--cloud`, or `--model <id>` against a cloud / OpenAI-compatible endpoint instead. `ferry install` skips the model downloads unless you pass `--with-local` (or set `FERRY_LOCAL=1`); on Ubuntu it also skips MLX, and may prompt you to `apt install zsh` (ferry is a zsh script); `avahi-daemon` (so `.local` mDNS names resolve) and `iproute2` are recommended.

## Device keys

Every client can hold **its own key** instead of the shared master key, so you can see which device spent what, cut off one lost laptop without re-keying the rest, and optionally cap a device.

- **Getting one is automatic.** Run the client bootstrap with the master key (`FERRY_MASTER_KEY=… curl …/client-bootstrap.sh | zsh`). A v1.39.0 host mints a device key named after the machine and the client stores only that (`api_key` in `~/.config/ferry/client.json`, written 0600), never the master. On a client that was bootstrapped before v1.39.0, the migrating run also redacts the old master key in ferry's config backups (`<name>.<UTC>.jsonc`, `claude.json.<UTC>.bak`) and leaves the rest of each backup intact — but only for the targets that migration actually touches: a narrow re-run with `--no-claude`, `--no-opencode`, or `--profiles-only` leaves the master key sitting in whatever live files the skipped target owns (e.g. `~/.config/ferry/claude.json`, the `.zshrc` wrapper lines, `~/.config/opencode/opencode.json`); re-run the bootstrap without the skip flags to clear it there too. Re-running the bootstrap against the same host address rotates the key under the same name. A different address for the same host (its IP instead of its `.local` name, say) mints a new `<name>-2`, so revoke the old one. Re-enrolling or `--replace`-ing a revoked name reactivates it. Passing an existing device key as `--key fk-…` stores it as `api_key` without enrolling. An older host just keeps the master-key setup. Existing clients keep working on the master key until they re-run the bootstrap; `ferry update` never touches credentials.
- **Managing them (host only):**

  ```bash
  ferry keys add ci-box --lanes flash --rpm 30 --budget-tokens 2000000 --expires 2027-01-01   # prints the key once
  ferry keys list                  # status, limits, tokens this month, requests this minute
  ferry keys revoke old-laptop     # refused from the next request on, no restart
  ferry keys set ci-box --rpm none # 'none' clears a limit
  ```

  Names are lower-cased to `[a-z0-9-]`; `master` and `host` are reserved.
- **Client routes only.** A device key works on inference (`/v1/chat/completions`, `/v1/completions`, `/v1/messages` and its `count_tokens`, `POST /v1/responses` and its `compact`, `/v1/embeddings`), the model lists, `/v1/ferry/fleet` and the health probe. Any other route answers 403 `route_not_allowed`. That covers litellm's admin API and UI, audio, images, files and batches. It also covers stored responses (GET/DELETE `/v1/responses/<id>`, its `input_items` and `cancel`), which no ferry client polls and which would re-meter a stored response's usage. Since v1.52.0 a device key also works on the Gemini-native generate routes (`POST /v1beta/models/<lane>:generateContent` and `:streamGenerateContent`), with the lane taken from the path and the same limits and metering. Other `/v1beta` routes (`countTokens` included) and the websocket routes (realtime, the responses socket) still refuse device keys with 403 or a 1008 close, because the front cannot limit or meter them yet: use the master key there. The master key is unaffected and still reaches everything.
- **Limits are optional.** `--lanes` accepts bare lanes (`flash`, which means any fleet's flash) or fleet lanes (`international.flash`); `orch` counts as `heavy`, `light` as `flash` and `super-light` as `super-flash`. A disallowed lane is a 403. `--rpm` caps one key's requests per minute across all front-door workers (429 with `Retry-After`). `--budget-tokens` caps **input + output tokens per calendar month (UTC)**, answered 429 `insufficient_quota` once spent. Tokens are charged once per request when its response completes (streams included, even if the client disconnects), so every request already in flight when the budget runs out may still finish: the overshoot can be more than one request. Limits and metering apply on every route a device key can reach that serves a model: the OpenAI- and Anthropic-style inference routes above. There are no USD budgets in v1.
- **Credentials.** A device key is accepted from any credential header litellm reads or from `?key=`; a `?key=` device key is removed from the URL before forwarding, so it never reaches the access log, and sending two different credentials alongside an `fk-` key is a 401.
- **Fleet identity.** A device key's name is its fleet identity, so a migrated client's sticky fleet is stored under that name. If it falls back to the default after migrating, re-select it with `ferry fleet use <fleet>` (a client can only select `domestic`).
- **Where it shows.** `ferry dash` has a *Device keys* card, and each live-feed row from a keyed request is prefixed with the calling key's name (or `master`). Every event record carries a `key` field holding the key's name, `master`, or empty.
- **Failure modes.** A corrupt `keys.json` refuses every device key (401) and a broken usage DB refuses them with a 503. Each problem gets one rate-limited line in the front log. The master key keeps working through both. A client that sends a device key alongside a different credential gets a 401 (ambiguous credentials). The `claude-ferry` wrappers therefore run Claude Code without an `ANTHROPIC_API_KEY` exported by your shell. Re-run `ferry claude` to refresh wrappers installed before this fix.
- **Files:** `~/.config/ferry/keys.json` (0600; hashes only, and a key is never stored or logged) and `~/.config/ferry/keys-usage.sqlite` (counters).

## Keyed LAN peers

A laptop on your LAN that runs its own agents can borrow this host's local model, behind a device key and an address allow-list. It is off by default. With no policy file, nothing here changes: loopback callers, the master key and every cloud lane behave as before.

- **What the policy does.** `~/.config/ferry/lan.json` (override with `FERRY_LAN_FILE`) holds `{"peers": "keyed", "allow": [...], "peer_local_inflight": N}`. A caller that is not on loopback must be inside `allow` **and** carry a device key. Loopback callers are unchanged. The front door re-reads the file on every request, so there is no reload.
- **Turn it on.**

  ```bash
  ferry keys add laptop-2 --lanes local-orch --sources 192.0.2.20 --concurrency 1
  ferry lan on --allow 192.0.2.0/24 --inflight 1
  ferry lan show
  ```

  `--sources` pins the key to those caller addresses and `--concurrency` caps its in-flight requests. `ferry lan on` refuses `0.0.0.0/0`, `::/0` and any entry wider than `/16`.
- **Undo.** `ferry lan off` removes the file and the host goes back to how it was before: any caller that reaches the port is served, gated only by the master key if one is set. A broken or unreadable file (a dangling symlink included) is not "off": every off-box caller is refused (403) until it is fixed or removed.
- **Deployment ids count.** The per-peer local cap also covers a local lane addressed by its deployment id (`local-orch-mlx`), so pin a peer key with `--lanes local-orch`, which refuses those ids outright.
- **What a peer can ask.** `GET /v1/ferry/info` (loopback, a device key or the master key; on a host with no master key and no `lan.json`, any caller, like the rest of the door) returns `{"models": {"local-orch": {"window": W, "cap": C}, "local-sub": {...}}}`: the local server's context window `W` (its `--max-kv-size`) and, when set, a per-request cap `C` (`FERRY_LOCAL_PEER_CAP`).
- **The bind stays as it is.** The port is not rebound and no firewall rule is added. The gate lives in the front door, so a peer outside `allow` or without a key is refused whatever address it reaches.

## Privacy

Everything runs on your own hardware and network. The front door answers only requests carrying the **master key** (`LITELLM_MASTER_KEY`) or a **[device key](#device-keys)** minted from it (a keyless request gets a 401; with [keyed LAN peers](#keyed-lan-peers) on, a non-loopback caller also has to sit inside the allow-list); a bootstrapped v1.39.0 client holds only its own revocable device key. The LAN transport is still **plain HTTP**, so that key travels in a header anyone sharing the wire can read: it is an auth layer, not encryption — enough to keep a neighbor's laptop or a misaddressed `curl` out, not enough for a hostile network. The hostile-network answer is [Tailscale Serve](#remote-access-tailscale). The MLX servers bind `127.0.0.1`, so the GPU lanes are reachable only through the front door. Cloud calls go host→provider over HTTPS using the host's keys, so **client devices never see the provider keys** — its ferry key is the one credential a client holds. The one transport built for an untrusted channel is `ferry drop` / `ferry pickup`, which encrypts before the data leaves the machine. Client telemetry (`ferry msg` / `ferry log`) is appended to `~/.config/ferry/client_logs.txt` on the host, outside any checkout. The observability stack binds to `127.0.0.1` only. A port published with `ferry relay` is reachable by anything that can reach the host on that port — whatever you `ferry expose` must carry its own authentication.

## Command reference

| Command | Mode | What it does |
|---|---|---|
| `install [--with-local]` | host | Install `uv`, `litellm` (+ `mlx-vlm` on macOS), link `ferry` globally; `--with-local` / `FERRY_LOCAL=1` also downloads the local models |
| `up [--with-local\|-c\|-m <id>\|-r\|--schematron\|--local-*\|-i]` / `down [--port P]` | host | **No args → the cloud lanes** on `8090` (local GPU lanes off); `--with-local` / `-a` / `--stack` (or `FERRY_LOCAL=1`) → the full stack, all eight lanes; `-r` → cloud only; `--local-*` → one GPU lane raw; `--schematron` → the extraction lane on its own door (`8094`); `-i` → interactive catalog. `down` stops everything; `--port P` retires one door |
| `status` | both | Host: per-lane listeners, memory, and served lane names. Client: connection health + the host's lanes |
| `update [--full] [--host\|--client] [--dry-run]` | both | Catch this machine up (host rebuilds and re-links, client re-pulls). `--full` also reloads the GPU lanes |
| `dash [--open] [--port P] [--ferry URL]` | host | Live route-proxy dashboard on `8091` (`--grafana` → full Grafana/VictoriaMetrics stack; also standalone `ferry-dash`) |
| `forwarder install\|uninstall\|status\|detect` | client | macOS: a launchd job (Apple's `perl`) relays `127.0.0.1` to the host, for tools Local Network privacy blocks from the LAN; `ferry opencode`/`claude` use it when it is up |
| `autostart install\|uninstall\|status` / `boot` | host | Survive a reboot: a launchd LaunchAgent runs `ferry boot` at login to bring the endpoint, share server and relay back (macOS) |
| `share` | host | Serve the client bootstrap + ferry transfer routes over the LAN (`8095`) |
| `auth-copilot login\|import\|status\|refresh\|models\|logout` | host | GitHub Copilot subscription sign-in for `github_copilot/*` lanes (not `ferry copilot`, which points the Copilot CLI at ferry) |
| `msg <text>` / `log` / `inbox` | client / host | Send a note or pipe stdin to the host's log; read it back dated and attributed |
| `fleet ls\|show\|use <name>` | both | List fleets, show resolved selections, set a caller's sticky fleet |
| `keys add\|list\|revoke\|set` | host | Per-device client keys: mint (shown once), list with usage, revoke, and set lane / RPM / monthly token limits |
| `relay` / `expose <port>` / `expose-vnc` / `expose-tmux` / `tmux` | host / client | Reverse expose: client dials out, host publishes its port (RFB preflight for VNC; `expose-tmux` publishes an sshd, the system one or a no-sudo one, and `ferry tmux` attaches a tmux session over ssh) |
| `serve-vnc [--bind ADDR] [--fetch]` | host | Browser VNC viewer + WebSocket bridge (default `8099`) |
| `offer [--as NAME] <path>...` / `get <name>` | host / client | Record files for clients (a name collision is refused; `.app` bundles keep their signature; `--selftest` offers a fixture); fetch an offered file/dir by name |
| `pull <model-id> [--transport http\|hf\|nc]` | client | Pull a model from the host cache (three transports) |
| `receive` / `send <path> <client-host>` | client / host | Netcat tar stream (default port `9099`) |
| `serve-hf` / `serve-proxy [--port P] [--bind ADDR]` / `env [--write]` | host / client | HF pass-through (8096) + HTTP(S) forward proxy (8097, every network unless `--bind` names one address); `env` emits the client's proxy exports |
| `drop <path>\|--msg <text>` / `pickup <blob>` | any | Encrypted off-LAN transfer (AES-256-CBC + HMAC, openssl) |
| `opencode [--local\|--cloud] [--key KEY] [--model M] [--small-model SM] [--housekeeper HK] [--super] [--keep N] [--no-default]` | dual | Take the opencode config over: agents pinned to lane names, `general` disabled, `light`/`standard` subagents added, snapshots first. `--key` writes the master key into the configs |
| `claude [--key KEY] [--wrappers]` | dual | Install the `claude-ferry*` wrappers pointing Claude Code at the ferry endpoint by lane name |
| `cline [--host H] [--port P] [--key KEY] [--model M] [--data-dir D] [--keep N]` | dual | Point Cline (VS Code) at the ferry endpoint: writes the `~/.cline` provider files (snapshot first, merged, `heavy` lane by default), records `~/.config/ferry/cline.json` for reset/cleanup |
| `codex [--host H] [--port P] [--key KEY] [--wrappers]` | dual | Install the `codex-ferry` (heavy) / `codex-ferry-flash` wrappers pointing the OpenAI Codex CLI at the ferry endpoint with `-c` overrides (`~/.codex` and `CODEX_HOME` never touched; key via env, not argv); records `~/.config/ferry/codex.json`. Codex 0.158+ only speaks `wire_api="responses"`, so the lane must serve `/v1/responses`; `/goal` works through the wrappers. Also writes `~/.config/ferry/codex-catalog.json` (tiers `heavy`/`medium`/`light`/`super-light`) because Codex validates `spawn_agent` model names client-side against its catalog; the wrappers run at high reasoning effort |
| `prime [--host H] [--port P] [--key KEY] [--model LANE] [--agent-dir DIR] [--keep N]` | dual | Add a `ferry` provider (OpenAI-compatible, every served lane as a model) to Prime Agent's `models.json` — text-surgical, comments and other providers kept, snapshot first; records `~/.config/ferry/prime.json`. Then `prime-agent --provider ferry --model heavy`. Verified end to end against prime-agent 0.9.8 (plain prompt, tool calls, `heavy` and `flash`) |
| `agents [--list\|--installed]` | dual | List the [agentic coding CLIs](#agentic-coding-clis) ferry can wire and which are installed |
| `pi` / `omp` / `gemini` / `qwen` / `openhands` / `interpreter` / `goose` / `aider` / `codewhale` / `reasonix` / `crush` / `kilo` / `kimi` / `copilot` `[--host H] [--port P] [--key KEY] [--model LANE] [--unwire] [--dry-run]` | dual | Wire that coding CLI to the ferry endpoint through a `<client>-ferry` wrapper, your config untouched; `--unwire` undoes it ([table](#agentic-coding-clis)) |
| `migrate [--dry-run] [--full] [--dir D]` | client | Promote this client into a host of its own ([how](docs/deep-dives.md#promoting-a-client-into-a-host)) |

`ferry --help` prints the built-in usage banner.

## FAQ

**Does any of my data leave the LAN?** Local-lane inference never leaves the host; cloud lanes call the provider from the host over HTTPS with the host's keys. Client↔host traffic is plain HTTP on your private network behind a ferry key (the master key or a per-device key) — for hostile networks, front the endpoint with [Tailscale](#remote-access-tailscale). See [Privacy](#privacy).

**Does it run on Linux?** The CLI, cloud proxy, dashboards, and LAN share/transfer run on macOS and Linux/Ubuntu. Local MLX GPU serving is macOS / Apple Silicon only — on Linux, `ferry up --with-local` degrades to the cloud lanes automatically. See [Platform support](#platform-support).

**Do clients need API keys?** No provider keys. A client holds one ferry key for the front door — its own [device key](#device-keys) from v1.39.0, or the shared master key on older setups; provider keys and OAuth subscription logins exist only on the host.

## Contributing

Issues and PRs are welcome — [open an issue](https://github.com/sblattj/llm-ferry/issues) for bugs, feature ideas, or provider-compatibility findings (they feed the [route forensics](docs/deep-dives.md#route-config-forensics)). Release notes live in [docs/releases/](docs/releases).

## Acknowledgments

- [LiteLLM](https://github.com/BerriAI/litellm) — ferry is built on its proxy routing, fallbacks, and provider adapters.
- [MLX](https://github.com/ml-explore/mlx) — Apple's machine-learning framework powering the local GPU lanes.

## Development

`ferry` is assembled from 40 per-domain modules in [`lib/`](lib/). The shipped `ferry` is a **generated** single file — clients fetch it as one script over the LAN — so edit the modules, regenerate, and commit both (`build.zsh --check` flags drift; don't hand-edit `ferry`):

```bash
./build.zsh --check    # regenerate ./ferry from lib/ferry-*.zsh; fail on drift
scripts/run-tests.zsh  # every suite; Python ones through uv with requirements-test.txt
```

How the suites are designed — real embedded Python against a throwaway `$HOME`, the client-scope end-to-end runs — is in [Deep dives](docs/deep-dives.md#test-suite-detail).

**Cutting a release.** Bump `VERSION`, commit (subject `release: vX.Y.Z, <headline>`, optionally with `docs/releases/vX.Y.Z.md` as the notes), then `git tag -a vX.Y.Z -m "vX.Y.Z: <headline>" && git push origin vX.Y.Z`. The push runs [`.github/workflows/release.yml`](.github/workflows/release.yml), which creates the GitHub Release if it does not exist yet: the title is always `vX.Y.Z: <headline>`, with no em dash whatever separator the source used, and its headline comes from the annotated tag's message (else the commit subject, the notes file's heading, the bare tag), the notes from the tag message's body (else `docs/releases/<tag>.md`, the commit body, `git log` since the previous tag), and the Latest marker only moves when the tag is the highest version. Preview exactly what it will publish with `python3 scripts/release-notes.py title|notes|latest vX.Y.Z`.

## License

MIT — see [LICENSE](LICENSE). © 2026 Stephen Blatt.
